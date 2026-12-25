# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Source-aware volume coordinator.

"Speaker volume" is one 0-100 number, but several attenuators sit on the chain:

    track_loudness × spotify_connect_vol × camilla_main_volume → DAC

This module owns which one carries the number. The canonical state persists at
``volume_persistence.configured_path()``, interpreted by ``VolumeState``.
Spotify is push-mode: its own slider carries `listening_level` and CamillaDSP
stays at 0 dB, asserting `main_mute` at 0% so that silence is a final-output
mute. Idle, AirPlay, Bluetooth and USB sink are camilla-master: CamillaDSP
`main_volume` carries `listening_level`. AirPlay's observations arrive from
shairport's volume hook (ADR-0206), Bluetooth's from bluealsa's volume signal
(ADR-0503).

Inbound observers live in `volume_observers.py`, started by jasper-mux
(ADR-0455). jasper-control builds a coordinator per request over the same
persistence file, so remote- and voice-driven changes converge.
"""
from __future__ import annotations

import asyncio
import logging
import os
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from jasper.volume.assistant_volume import (
    EffectiveVolumeContext,
    VolumeContextPublication,
    VolumeContextPublisher,
    volume_context_publisher_for_runtime,
)
from jasper.identity.speaker_name import runtime_name as speaker_runtime_name
from jasper.platform.log_event import log_event
from jasper.local_sources import librespot_state
from jasper.local_sources.music_sources import Source, VolumeMode, volume_mode
from jasper.volume import volume_push_sources
from jasper.local_sources.renderer import RendererClient, audible_source
from jasper.volume.volume_echo import (
    is_own_echo,
    is_recent_cross_process_write,
    stamp_outbound,
)
from jasper.volume.volume_carrier import CamillaCarrier
from jasper.volume.volume_measurement_gate import MeasurementGate
from jasper.camilla.volume_owner import VolumeOwner, volume_owner as registered_volume_owner
from jasper.volume.volume_scales import PhoneScale, native_to_listening_level
from jasper.volume.volume_curve import (
    canonical_target_db,
    main_mute_for_level,
    percent_to_db,
)
from jasper.volume.volume_handoff import VolumeHandoff
from jasper.volume.volume_reconcile import VolumeReconciler, converged, read_fader_hold
from jasper.volume.volume_state import VolumeState, OutboundStamp
from jasper.volume.volume_persistence import (
    FIRST_BOOT_DEFAULT_PCT,
    REGRESS_AFTER_SEC,
    REGRESS_SAFE_HIGH_PCT,
    REGRESS_SAFE_LOW_PCT,
    VolumePersistence,
    configured_path as volume_state_path,
    regress_listening_level_if_stale,
)

if TYPE_CHECKING:
    from jasper.volume.volume_handoff import SourceHandoff
    from jasper.camilla.client import CamillaController

logger = logging.getLogger("jasper.volume_coordinator")


class VolumeCoordinator:
    """Owns canonical volume intent and dispatches its effective level.

    The active source is asked for on every call, not cached, so an "I just hit
    pause" transition stays correct. The coordinator owns no observer task, so
    a short-lived instance needs no cleanup.

    ``volume_owner`` is the process's registered fader owner; ``None`` builds
    this coordinator's own (``CamillaCarrier``).
    """

    def __init__(
        self,
        *,
        camilla: "CamillaController",
        persistence: VolumePersistence,
        backend: "RendererClient",
        spotify_router: Any | None = None,
        spotify_device_name: str = "JTS",
        volume_context_publisher: VolumeContextPublisher | None = None,
        handoff_settle_sec: float = 0.45,
        push_settle_sec: float = 0.75,
        volume_owner: VolumeOwner | None = None,
    ) -> None:
        # Holds the HOUSEHOLD claim: the level the speaker plays at when
        # nothing outranks it.
        self._carrier = CamillaCarrier(camilla=camilla, volume_owner=volume_owner)
        self._persistence = persistence
        self._backend = backend
        # librespot 0.8.0 has no local HTTP control API, so Spotify's volume
        # goes through its Web API. None or empty makes the push a logged no-op.
        self._spotify_router = spotify_router
        self._spotify_device_name = spotify_device_name

        # initialize() or load_persisted_level() loads it.
        self._level: int = FIRST_BOOT_DEFAULT_PCT
        self._phone = PhoneScale()
        # The level to restore on unmute; None = not muted.
        self._pre_mute_level: int | None = None
        # Identity of the current temporary mute. An observation proves with it
        # that this exact mute reached a push-mode renderer before a later
        # nonzero reading counts as a user change.
        self._mute_token: str | None = None
        self._confirmed_push_mute_tokens: dict[Source, str] = {}
        self._last_outbound: dict[Source, OutboundStamp] = {}
        # One lock for all level mutations: voice tool, remote and observer race.
        self._lock = asyncio.Lock()

        self._measurement = MeasurementGate()
        self._reconciler = VolumeReconciler(
            carrier=self._carrier,
            measurement=self._measurement,
            graph_mutation_in_progress=lambda: camilla.graph_mutation_in_progress(),
            active_source=lambda: self.active_source(),
            refresh=lambda: self._refresh_from_disk(),
            effective_level=lambda: self._effective_level(),
            mutation=lambda: self._mutation(),
            save_now=lambda db: self._persistence.save_now(db),
        )
        self._publication = VolumeContextPublication(
            publisher=volume_context_publisher,
            lock=self._lock,
            load=lambda: self._persistence.load(),
            cached=lambda: (self._level, self._pre_mute_level),
            read_carrier=lambda: self._carrier.read_volume_and_mute(),
            active_source=lambda: self.active_source(),
        )
        self._handoff = VolumeHandoff(
            effective_level=lambda: self.get_volume_state().effective_percent,
            read_carrier=lambda: self._carrier.read_volume_and_mute(),
            persisted_carrier=lambda: self._persisted_main_volume_db(),
            write_guard=lambda db, *, context, persist: self._set_camilla_db(
                db, context=context, persist=persist,
            ),
            push_source=lambda source, level: self._push_source(source, level),
            write_level=lambda level: self._set_camilla(level),
            handoff_settle_sec=handoff_settle_sec,
            push_settle_sec=push_settle_sec,
        )

    def get_listening_level(self) -> int:
        """The remembered level (0-100): the restore target while muted. The
        level in effect is ``get_volume_state().effective_percent``."""
        return self._level

    def get_volume_state(self) -> VolumeState:
        """The canonical state, read fresh from disk."""
        self._refresh_from_disk()
        return self._current_volume_state()

    def _current_volume_state(self) -> VolumeState:
        return VolumeState(
            listening_level=max(0, min(100, int(self._level))),
            pre_mute_level=self._pre_mute_level,
            mute_token=self._mute_token,
        )

    def source_observation_revision(self, source: Source) -> str | None:
        """The state-machine identity a source observer must compare with the
        native value: two rapid mutes can both present zero."""
        if volume_mode(source) != VolumeMode.PUSH:
            return None
        record = self._persistence.load()
        return record.mute_token if record is not None else None

    def _effective_level(self) -> int:
        return self._current_volume_state().effective_percent

    def load_persisted_level(self) -> int:
        """Load the persisted level and mute state into this instance, in place
        of the constructor defaults. Returns the level."""
        self._refresh_from_disk()
        return self._level

    def is_muted(self) -> bool:
        return self._pre_mute_level is not None

    @asynccontextmanager
    async def _mutation(self, *, refresh: bool = True):
        """Serialize one volume intent locally and across JTS daemons."""
        async with self._lock:
            async with self._persistence.operation_lock():
                if refresh:
                    self._refresh_from_disk()
                yield

    @asynccontextmanager
    async def source_handoff_operation(self):
        """Serialize one mux lane handoff with every volume mutation.

        The mux must hold this lease from carrier preparation through fan-in
        selection, carrier finalization and publication of its new winner.
        Otherwise an old source's observation can still look authoritative
        after fan-in has exposed the new lane, and clear that lane's
        protective Camilla guard.
        """
        async with self._mutation():
            yield

    async def initialize(self) -> tuple[int, str]:
        """Compute the boot listening_level (with the stale-level regression)
        and apply it. Returns ``(target_level, reason)``.

        Nothing is applied while a measurement may hold the fader. A boot write
        does NOT bump last_used_at: that would mask a stale level on every
        restart and defeat the regression.
        """
        record = self._persistence.load()
        target_level, reason = regress_listening_level_if_stale(
            record,
            stale_after_sec=REGRESS_AFTER_SEC,
            safe_low_pct=REGRESS_SAFE_LOW_PCT,
            safe_high_pct=REGRESS_SAFE_HIGH_PCT,
            first_boot_default_pct=FIRST_BOOT_DEFAULT_PCT,
        )
        async with self._mutation():
            self._level = target_level
            source = await self.active_source()
            # At push-mode 0% Camilla's main_mute is the content mute guarantee
            # (while a hold defers this write, the observer's first reading
            # asserts it). A held fader is the run's: the reconciler restores a
            # camilla-master level by its own rule. See ADR-0368.
            hold = await read_fader_hold()
            if hold is not None:
                log_event(
                    logger,
                    "volume.boot_restore_deferred",
                    reason="measurement_hold",
                    hold=hold,
                    source=source.value,
                )
                if volume_mode(source) == VolumeMode.CAMILLA_MASTER:
                    self._persistence.save_now(percent_to_db(target_level))
            elif volume_mode(source) == VolumeMode.CAMILLA_MASTER:
                await self._set_camilla(target_level)
            else:
                # No guard at boot: the dispatch below guards if its push fails.
                pin_db = canonical_target_db(target_level, VolumeMode.PUSH, None)
                await self._set_camilla_db(
                    pin_db,
                    context="boot_push_pin",
                    persist=True,
                )
                logger.info(
                    "boot: %s already active (push-mode); camilla "
                    "pinned at %.1f dB",
                    source.value, pin_db,
                )
                await self._dispatch(
                    target_level, persist=False, user_change=False,
                )
            # A mute is per session: a power cycle wakes unmuted.
            self._pre_mute_level = None
            self._mute_token = None
            self._persistence.save_mute_state(None, None)
            self._persistence.save_listening_level(
                target_level, mark_user_change=False,
            )
        await self.publish_volume_context()
        return target_level, reason

    async def set_listening_level(self, percent: int) -> int:
        """Set the level (clamped to 0..100), dispatch and persist it. Returns
        the level applied."""
        target = max(0, min(100, int(percent)))
        async with self._mutation():
            self._refresh_from_disk()
            self._measurement.refuse_level_write()
            self._level = target
            self._pre_mute_level = None  # any explicit set clears mute state
            self._mute_token = None
            self._persistence.save_mute_state(None, None)
            await self._publish_then_dispatch(
                target, context="set_listening_level_intent",
            )
        await self.publish_volume_context(phase="converged")
        return target

    async def adjust_listening_level(self, delta: int) -> int:
        """Bump the level by `delta` (positive = louder), clamped. Returns the
        new level."""
        async with self._mutation():
            self._refresh_from_disk()
            target = max(0, min(100, self._level + int(delta)))
            self._measurement.refuse_level_write()
            self._level = target
            self._pre_mute_level = None
            self._mute_token = None
            self._persistence.save_mute_state(None, None)
            await self._publish_then_dispatch(
                target, context="adjust_listening_level_intent",
            )
        await self.publish_volume_context(phase="converged")
        return target

    async def _publish_then_dispatch(
        self, level: int, *, context: str, restore_level: int | None = None,
    ) -> None:
        """The verbs' shared tail: publish intent, assert ``main_mute`` when
        the intent mutes, then dispatch ``level``. Caller holds ``_mutation``.

        A temporary mute passes its ``restore_level``: fan-in hears that level,
        muted, and the dispatched level is not persisted.
        """
        muted = restore_level is not None or main_mute_for_level(level)
        source = await self.active_source()
        # Fan-in is the immediate TTS stop and does not depend on Camilla
        # being healthy, so it comes before the final-output mute.
        await self._publication.publish_intent(
            source,
            level if restore_level is None else restore_level,
            muted=muted,
        )
        # Local and safety-critical: never wait for a Spotify cloud round trip
        # before this mute.
        if muted:
            await self._carrier.write_main_mute(True, context=context)
        await self._dispatch(level, persist=restore_level is None, source=source)

    async def _mute_locked(self) -> int:
        """Apply mute; the caller holds ``_mutation``."""
        if self._pre_mute_level is None and self._level > 0:
            self._pre_mute_level = self._level
            self._mute_token = uuid4().hex
        saved = self._pre_mute_level or 0
        self._persistence.save_mute_state(
            self._pre_mute_level,
            self._mute_token,
        )
        await self._publish_then_dispatch(
            0, context="mute_intent", restore_level=saved,
        )
        return saved

    async def mute(self) -> int:
        """Silence the speaker and return the pre-mute level. Persisted, so an
        unmute on another coordinator instance can see it."""
        async with self._mutation():
            saved = await self._mute_locked()
        await self.publish_volume_context(phase="converged")
        return saved

    async def _unmute_locked(self, fallback_level: int = 50) -> int:
        """Apply unmute; the caller holds ``_mutation``.

        Every unmute path lands here, so the measurement refusal sits here once.
        """
        self._measurement.refuse_level_write()
        target = (
            self._pre_mute_level
            if self._pre_mute_level is not None
            else fallback_level
        )
        target = max(0, min(100, int(target)))
        self._pre_mute_level = None
        self._mute_token = None
        self._persistence.save_mute_state(None, None)
        self._level = target
        await self._publish_then_dispatch(target, context="unmute_intent")
        return target

    async def unmute(self, fallback_level: int = 50) -> int:
        """Restore the pre-mute level, or the fallback. Returns it."""
        async with self._mutation():
            target = await self._unmute_locked(fallback_level)
        await self.publish_volume_context(phase="converged")
        return target

    async def set_muted(
        self,
        want_muted: bool,
        *,
        fallback_level: int = 50,
    ) -> VolumeState:
        """Idempotently apply explicit mute intent under one atomic decision."""
        changed = False
        async with self._mutation():
            if want_muted and self._pre_mute_level is None:
                await self._mute_locked()
                changed = True
            elif not want_muted and self._pre_mute_level is not None:
                await self._unmute_locked(fallback_level)
                changed = True
            state = self._current_volume_state()
        if changed:
            await self.publish_volume_context(phase="converged")
        return state

    async def toggle_mute(self, *, fallback_level: int = 50) -> VolumeState:
        """Toggle temporary mute under one cross-process atomic decision."""
        async with self._mutation():
            if self._pre_mute_level is not None:
                await self._unmute_locked(fallback_level)
            else:
                await self._mute_locked()
            state = self._current_volume_state()
        await self.publish_volume_context(phase="converged")
        return state

    def _refresh_from_disk(self) -> None:
        """Load the persisted state, so a write from another process (a remote
        twist or a mute through jasper-control) is not computed over."""
        record = self._persistence.load()
        if record is None:
            return  # A failed read is not a reset: keep this process's state.
        state = VolumeState.from_record(record)
        self._level = state.listening_level
        self._pre_mute_level = state.pre_mute_level
        self._mute_token = state.mute_token

    async def observe_source_volume(
        self,
        source: Source,
        native_value: float | int,
        *,
        initial: bool = False,
    ) -> bool:
        """Inbound observer entrypoint; `native_value` is in percent.

        Unless it is an echo, the canonical level becomes that percentage, or
        for a Bluetooth phone the level that its volume scales (ADR-0503).
        Returns False when the observation was deliberately declined.
        """
        level = native_to_listening_level(source, native_value)
        if level is None:
            logger.debug("observe_source_volume: unknown source %s", source)
            return False
        if await self._ignore_inactive_source(source, level):
            return False
        publish_needed = False
        async with self._mutation(refresh=False):
            if await self._ignore_moved_source(source, level):
                return False
            if level > 0 and self._measurement.holds_fader():
                return False
            persisted_pre_mute, persisted_mute_token = self._persisted_mute_latch()
            push_mode = volume_mode(source) == VolumeMode.PUSH
            if self._defer_initial_while_latched(
                source, level, persisted_pre_mute,
                push_mode=push_mode, initial=initial,
            ):
                return False
            if persisted_pre_mute is None:
                self._confirmed_push_mute_tokens.pop(source, None)
            if persisted_pre_mute is not None and push_mode and level == 0:
                # Before own-echo suppression: the first observed zero is the
                # durable barrier that makes a later nonzero observation
                # trustworthy.
                publish_needed = await self._confirm_push_mute_zero(
                    source, persisted_mute_token,
                )
            elif (
                persisted_pre_mute is not None and push_mode
                and self._defer_until_mute_zero(source, level, persisted_mute_token)
            ):
                return False
            elif self._ignore_echo(source, level):
                return False
            else:
                self._refresh_from_disk()
                keeps_mute = False
                if source == Source.BLUETOOTH:
                    # Only a move up of the phone ends a mute.
                    keeps_mute = self.is_muted() and (
                        initial or level <= self._phone.reading
                    )
                    level = self._phone.apply(level, self._level, first=initial)
                if keeps_mute:
                    self._level = self._pre_mute_level = level
                    self._persistence.save_mute_state(level, self._mute_token)
                    self._persistence.save_listening_level(level)
                    publish_needed = True
                elif level == self._level and self._pre_mute_level is None:
                    publish_needed = await self._sync_observed_carrier(source, level)
                else:
                    await self._accept_user_side_change(source, level)
                    publish_needed = True
        if publish_needed:
            # After the mutation lock is released: volume commands must not
            # queue behind Camilla reads and IPC.
            await self.publish_volume_context()
        return True

    async def _ignore_inactive_source(self, source: Source, level: int) -> bool:
        active = await self.active_source()
        if active != source:
            logger.debug(
                "observe %s: ignoring %d%% because active source is %s",
                source.value, level, active.value,
            )
            return True
        return False

    async def _ignore_moved_source(self, source: Source, level: int) -> bool:
        """Ask for the active source again, now under the lease: mux may have
        moved to another lane while this observation was queued."""
        active = await self.active_source()
        if active != source:
            self._refresh_from_disk()
            logger.debug(
                "observe %s: ignoring queued %d%% because active source "
                "became %s",
                source.value,
                level,
                active.value,
            )
            return True
        return False

    def _persisted_mute_latch(self) -> tuple[int | None, str | None]:
        """The persisted ``pre_mute_level`` and ``mute_token``, read without
        refreshing the cache.

        A mute may have landed through another process, so the latch comes from
        disk. The cached level must stay until `is_recent_cross_process_write`
        has compared it with disk: an early refresh would erase the evidence
        that another process just moved the canonical level.
        """
        record = self._persistence.load()
        if record is None:
            return None, None
        return record.pre_mute_level, record.mute_token

    def _defer_initial_while_latched(
        self, source: Source, level: int, persisted_pre_mute: int | None,
        *, push_mode: bool, initial: bool,
    ) -> bool:
        """USB's bridge publishes the mixer's current value when it starts or
        becomes active. That is no proof of user intent and must not erase a
        mute asserted elsewhere. A phone's first reading keeps the mute by
        itself (ADR-0503)."""
        if (
            initial and persisted_pre_mute is not None
            and not push_mode and source != Source.BLUETOOTH
        ):
            self._refresh_from_disk()
            logger.debug(
                "observe %s: deferring initial %d%% while mute is latched",
                source.value,
                level,
            )
            return True
        return False

    async def _confirm_push_mute_zero(
        self, source: Source, persisted_mute_token: str | None,
    ) -> bool:
        """A push-mode mute writes 0 to the renderer, perhaps from another
        process whose outbound stamp we cannot see. The observed 0 confirms
        this exact mute; it is not a new 0% edit that destroys the restore
        level. Returns whether a Camilla write landed."""
        assert persisted_mute_token is not None
        self._confirmed_push_mute_tokens[source] = persisted_mute_token
        self._refresh_from_disk()
        _, publish_needed = (
            await self._handoff.confirm_push_mode_carrier_with_mutation(
                source,
                0,
                context=f"observe_{source.value}_mute_confirmed",
                include_live_guard=True,
            )
        )
        return publish_needed

    def _defer_until_mute_zero(
        self, source: Source, level: int, persisted_mute_token: str | None,
    ) -> bool:
        """mute() persists intent before the slow Spotify push. Until zero is
        seen for the same durable token, a nonzero reading can only be the
        pre-push value or an ambiguous concurrent edit; mute intent wins."""
        if self._confirmed_push_mute_tokens.get(source) != persisted_mute_token:
            assert persisted_mute_token is not None
            self._refresh_from_disk()
            logger.debug(
                "observe %s: deferring %d%% until mute token %s reaches "
                "renderer zero",
                source.value,
                level,
                persisted_mute_token[:8],
            )
            return True
        return False

    def _ignore_echo(self, source: Source, level: int) -> bool:
        if is_own_echo(self._last_outbound, source, level):
            logger.debug(
                "observe %s: %d%% within echo window — "
                "ignoring (own write)",
                source.value,
                level,
            )
            return True
        if is_recent_cross_process_write(self._persistence, self._level, level):
            self._refresh_from_disk()
            logger.debug(
                "observe %s: %d%% within persistence echo window — "
                "ignoring (recent external write)",
                source.value, level,
            )
            return True
        return False

    async def _sync_observed_carrier(self, source: Source, level: int) -> bool:
        """Bring the carrier to an observed level. Returns whether a Camilla
        write landed."""
        if volume_mode(source) == VolumeMode.CAMILLA_MASTER:
            return await self._sync_camilla_observed_level(source, level)
        carrier_ok, publish_needed = (
            await self._handoff.confirm_push_mode_carrier_with_mutation(
                source,
                level,
                context=f"observe_{source.value}_push_confirmed",
                include_live_guard=True,
            )
        )
        return carrier_ok and publish_needed

    async def _accept_user_side_change(self, source: Source, level: int) -> None:
        logger.info(
            "observe %s: user-side change %d%% → %d%%",
            source.value, self._level, level,
        )
        self._level = level
        self._pre_mute_level = None
        self._mute_token = None
        self._persistence.save_mute_state(None, None)
        self._confirmed_push_mute_tokens.pop(source, None)
        self._persistence.save_listening_level(level)
        await self._sync_observed_carrier(source, level)

    async def _sync_camilla_observed_level(
        self, source: Source, level: int,
    ) -> bool:
        """Apply an observed source-side level when Camilla is the carrier: the
        host mixer is not the final attenuator, so both ``listening_level`` and
        Camilla's ``main_volume`` must move. Returns whether a Camilla write
        landed."""
        expected_db = percent_to_db(level)
        expected_mute = main_mute_for_level(level)
        current_db, current_mute = await self._carrier.read_volume_and_mute()
        if converged(expected_db, expected_mute, current_db, current_mute):
            return False
        ok = await self._set_camilla(level)
        log_event(
            logger,
            "volume.observed_carrier_sync",
            # `level` is a reserved log_event param, so the fields ride fields=.
            fields={
                "source": source.value,
                "level": f"{level}%",
                "current_db": "unknown" if current_db is None else f"{current_db:.2f}",
                "expected_db": f"{expected_db:.2f}",
                "drift_db": "unknown" if current_db is None else f"{expected_db - current_db:+.2f}",
                "current_mute": "unknown" if current_mute is None else str(current_mute).lower(),
                "expected_mute": str(expected_mute).lower(),
                "result": "accepted" if ok else "failed",
            },
        )
        return ok

    async def _dispatch(
        self,
        level: int,
        *,
        persist: bool,
        user_change: bool = True,
        source: Source | None = None,
    ) -> None:
        """Push `level` to the active source (or Camilla) and optionally
        persist it. Caller holds the mutation lock and passes ``source`` when
        it already probed it. ``user_change=False`` (boot restore) leaves
        ``last_used_at`` alone.

        A push-mode source normally leaves Camilla at 0 dB. The exceptions are
        the 0% mute and a failed push, which Camilla then guards: every
        renderer lane flows through it. AirPlay is camilla-master because
        shairport-sync cannot reliably reflect a receiver-originated AirPlay 2
        volume back to iOS/macOS (ADR-0176).
        """
        source = source if source is not None else await self.active_source()
        try:
            if volume_mode(source) == VolumeMode.PUSH:
                await self._handoff.push_or_guard(
                    source,
                    level,
                    confirm_context=f"dispatch_{source.value}_push_confirmed",
                    guard_context=f"dispatch_{source.value}_degraded",
                    warning_prefix=f"{source.value} volume dispatch failed",
                    guarded_warning_suffix=(
                        "; camilla guarded at {guard_db:.1f} dB for "
                        "{level:d}%"
                    ),
                )
            else:
                # The gadget's mixer and the phone are observed only and never
                # written back (ADR-0281, ADR-0503).
                await self._set_camilla(level)
        finally:
            if persist:
                self._persistence.save_listening_level(
                    level, mark_user_change=user_change,
                )

    async def prepare_source_handoff(
        self, prev_source: Source, current_source: Source, *, reason: str,
    ) -> SourceHandoff:
        return await self._handoff.prepare_source_handoff(
            prev_source, current_source, reason=reason,
        )

    async def finalize_source_handoff(self, handoff: SourceHandoff) -> bool:
        return await self._handoff.finalize_source_handoff(handoff)

    async def abort_source_handoff(self, handoff: SourceHandoff) -> bool:
        return await self._handoff.abort_source_handoff(handoff)

    async def effective_volume_context(self) -> EffectiveVolumeContext:
        return await self._publication.snapshot()

    async def publish_volume_context(self, *, phase: str = "snapshot") -> None:
        await self._publication.publish(phase=phase)

    async def note_measurement_active(self, active: bool) -> None:
        """Raise or lower the measurement hold on this process's level doors
        and its drift reconciler."""
        await self._measurement.note_active(active)

    async def get_camilla_target_db(self) -> float:
        """The absolute camilla.main_volume that should be in effect now,
        ignoring any active duck. A duck holder releases against this, so the
        fader lands at the canonical level whatever the duck delta was.

        Refreshes from disk first: jasper-control and jasper-voice each cache
        listening_level, and a stale one would land Camilla tens of dB from the
        user's intent after a duck."""
        self._refresh_from_disk()
        effective_level = self._effective_level()
        source = await self.active_source()
        return canonical_target_db(
            effective_level, volume_mode(source), self._persisted_main_volume_db(),
        )

    async def maybe_reconcile_camilla(self, source: Source | None = None) -> None:
        await self._reconciler.maybe_reconcile_camilla(source)

    @property
    def reconcile_deferred(self) -> bool:
        """Whether the last reconcile tick stood down for a DSP writer or a
        measurement."""
        return self._reconciler.reconcile_deferred

    async def active_source(self) -> Source:
        return await audible_source(self._backend)

    @property
    def volume_owner(self) -> VolumeOwner:
        """This process's fader owner, for the claim holders that share it: a
        coordinator built without one has a separate claim ledger."""
        return self._carrier.volume_owner

    async def _set_camilla_db(
        self, db: float, *, context: str, persist: bool,
    ) -> bool:
        """Set raw Camilla main_volume dB and its mute; False when a write
        fails. With `persist=True`, the dB is saved only once it lands."""
        ok = await self._carrier.write_db_with_mute(db, context=context)
        if ok and persist:
            self._persistence.save_now(db)
        return bool(ok)

    def _persisted_main_volume_db(self) -> float | None:
        record = self._persistence.load()
        return record.main_volume_db if record is not None else None

    def _stamp_outbound(self, source: Source) -> None:
        stamp_outbound(self._last_outbound, source)

    async def _push_source(self, source: Source, level: int) -> bool:
        """Push `level` to a push-mode source's own slider; stamp the echo."""
        if source != Source.SPOTIFY:
            logger.warning(
                "source handoff: %s is not a push-mode source", source.value,
            )
            return False
        ok = await volume_push_sources.push_spotify_volume(
            self._spotify_router, self._spotify_device_name, level,
        )
        if ok:
            self._stamp_outbound(source)
        return bool(ok)

    async def _set_camilla(self, level: int) -> bool:
        db = percent_to_db(level)
        target_mute = main_mute_for_level(level)
        # best_effort: a remote twist during a 2 s Camilla restart must still
        # persist the level. The next write re-applies it once Camilla is back.
        ok = await self._carrier.write_db_with_mute(
            db, context="set_camilla",
        )
        # Even when the write failed: the on-disk schema keeps a coherent dB
        # mirror of listening_level.
        self._persistence.save_now(db)
        log_event(
            logger,
            "volume.camilla_set",
            # `level` is a reserved log_event param, so the fields ride fields=.
            fields={
                "level": f"{level}%",
                "target_db": f"{db:.1f}",
                "muted": str(target_mute).lower(),
                "result": "accepted" if ok else "failed",
            },
        )
        return bool(ok)


def build_volume_coordinator(
    *,
    camilla: "CamillaController",
    backend: "RendererClient",
    spotify_router: Any | None = None,
    volume_owner: VolumeOwner | None = None,
) -> VolumeCoordinator:
    """The daemon-side assembly: persisted level loaded, speaker name and
    context publisher wired."""
    coordinator = VolumeCoordinator(
        camilla=camilla,
        persistence=VolumePersistence(volume_state_path()),
        backend=backend,
        spotify_router=spotify_router,
        spotify_device_name=speaker_runtime_name(),
        volume_context_publisher=volume_context_publisher_for_runtime(os.environ),
        volume_owner=volume_owner,
    )
    coordinator.load_persisted_level()
    return coordinator


def load_one_shot_coordinator(camilla: "CamillaController") -> VolumeCoordinator:
    """The one-shot reader assembly: persisted level loaded, the process's
    registered fader owner, and no speaker name or context publisher."""
    coordinator = VolumeCoordinator(
        camilla=camilla,
        persistence=VolumePersistence(volume_state_path()),
        backend=RendererClient(librespot_state_path=librespot_state.configured_path()),
        volume_owner=registered_volume_owner(),
    )
    coordinator.load_persisted_level()
    return coordinator
