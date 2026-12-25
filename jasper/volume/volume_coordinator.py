# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Source-aware volume coordinator.

The user perceives "speaker volume" as one 0-100 number. Underneath,
several attenuators sit on the real audio chain:

    track_loudness × spotify_connect_vol × camilla_main_volume → DAC

This module owns which one the number applies to. One canonical state
persists at ``volume_persistence.configured_path()``, interpreted by
``VolumeState`` as ``listening_level`` plus temporary mute intent. Spotify
is push-mode: its own protocol slider carries `listening_level` and
CamillaDSP stays at 0 dB, asserting `main_mute` at 0% so content/music zero
is a final-output mute rather than source-side attenuation. Idle, AirPlay,
Bluetooth, and USB sink are camilla-as-master: CamillaDSP `main_volume`
carries `listening_level`. AirPlay's inbound observation arrives from
shairport's volume hook (ADR-0206), Bluetooth's from bluealsa's volume signal
(ADR-0503).

Every outbound write timestamps itself per source; an inbound observation of
the same source within `ECHO_WINDOW_SEC` (500 ms) is treated as our own echo
and ignored — this also covers a short stale-read window where a poll lands
before the protocol surface has caught up with our write.

This file is the dispatch layer. Inbound observers live in
`volume_observers.py`, started by jasper-mux at boot (ADR-0455);
jasper-control's per-request coordinators share the same persistence file, so
remote- and voice-driven changes converge.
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
from jasper.volume.volume_scales import native_to_listening_level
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

    Persisted fields are interpreted through ``VolumeState``; the active
    source decides only which attenuator carries ``effective_percent``.

    The coordinator does NOT cache active_renderers() across calls —
    RendererClient.active_renderers() is itself fast (<100 ms typical)
    and re-querying on each volume command keeps "I just hit pause"
    transitions correct.

    Instances are async-first. Sync callers (control daemon HTTP
    handlers) wrap with asyncio.run(...). That spins a fresh event
    loop per request — fine at remote-tick rate (~10/s peak), and
    avoids cross-daemon coordination of a shared loop.

    Inbound observers are separate ``VolumeObserver`` instances owned by
    jasper-mux. The coordinator does not create or own observer tasks;
    short-lived control-daemon instances therefore need no observer cleanup.

    Short-lived builders in a process that registered a fader owner pass it
    as ``volume_owner``; ``None`` builds this coordinator's own
    (``CamillaCarrier``).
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
        # The coordinator holds the HOUSEHOLD claim — the standing level the
        # speaker plays at when nothing outranks it.
        self._carrier = CamillaCarrier(camilla=camilla, volume_owner=volume_owner)
        self._persistence = persistence
        self._backend = backend
        # Multi-account Spotify router for Web API volume control.
        # librespot 0.8.0 has no local HTTP control API, so to set
        # Spotify volume we go: coordinator → spotipy → Spotify
        # cloud → spirc → librespot. Optional; if None or empty,
        # the Spotify push is a no-op (logged as warning).
        self._spotify_router = spotify_router
        self._spotify_device_name = spotify_device_name

        # Canonical level. Loaded from persistence by initialize();
        # before that, the level a record without one projects.
        self._level: int = FIRST_BOOT_DEFAULT_PCT
        # One move of a phone up from 0 % or from the 1 % floor goes no higher
        # than either of these. See ADR-0503.
        self._level_above_floor: int = REGRESS_SAFE_LOW_PCT
        self._level_before_bottom: int = REGRESS_SAFE_LOW_PCT
        # Mute state. None = not muted; int = pre-mute level to
        # restore on unmute.
        self._pre_mute_level: int | None = None
        # Durable identity of the current temporary-mute transition. Source
        # observers use it to prove they have seen this exact mute reach a
        # push-mode renderer before accepting a later nonzero user change.
        self._mute_token: str | None = None
        self._confirmed_push_mute_tokens: dict[Source, str] = {}
        # Echo-prevention timestamps, per source.
        self._last_outbound: dict[Source, OutboundStamp] = {}
        # One lock for all level mutations — coordinator is async-
        # single-threaded but multiple consumers (voice tool, remote
        # via UDS, observer) can race.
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

    # ------------------------------------------------------------------
    # Public API — read state
    # ------------------------------------------------------------------

    def get_listening_level(self) -> int:
        """Current remembered listening level (0-100).

        This remains the restore target while temporarily muted. External
        callers that need the currently effective level must use
        ``get_volume_state()``.
        """
        return self._level

    def get_volume_state(self) -> VolumeState:
        """Return the fresh canonical state shared by every process/surface."""
        self._refresh_from_disk()
        return self._current_volume_state()

    def _current_volume_state(self) -> VolumeState:
        """Interpret the already-loaded fields without another disk read."""
        return VolumeState(
            listening_level=max(0, min(100, int(self._level))),
            pre_mute_level=self._pre_mute_level,
            mute_token=self._mute_token,
        )

    def source_observation_revision(self, source: Source) -> str | None:
        """Return state-machine identity relevant to a source observer.

        The native renderer value alone is not enough to deduplicate an
        observation: two rapid mute transitions can both present zero. Expose
        only the opaque revision needed by the observer; interpretation stays
        owned by this coordinator.
        """
        if volume_mode(source) != VolumeMode.PUSH:
            return None
        record = self._persistence.load()
        return record.mute_token if record is not None else None

    def _effective_level(self) -> int:
        return self._current_volume_state().effective_percent

    def load_persisted_level(self) -> int:
        """Re-read state from disk into the in-memory cache. Used by
        sync callers (jasper-control HTTP handlers) that build a fresh
        coordinator per request — they want the current canonical
        level and mute state, not the constructor defaults.

        Refreshes both listening_level and pre_mute_level so a click
        on the volume-knob's mute button can correctly detect prior
        mute state set by an earlier click that ran in a different
        coordinator instance. Returns the loaded level."""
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
        selection, carrier finalization, and publication of its new winner.
        Otherwise an old source's observer can still look authoritative after
        fan-in has already exposed the new lane and can clear that lane's
        protective Camilla guard.
        """
        async with self._mutation():
            yield

    # ------------------------------------------------------------------
    # Public API — initialize / boot
    # ------------------------------------------------------------------

    async def initialize(self) -> tuple[int, str]:
        """Read persistence, compute the boot listening_level (with
        idle-reset / safety regression), apply it. Returns the
        (target_level, reason) for logging.

        Apply-side: if a source is already active when we boot (rare —
        usually jasper-mux starts before any music), we still write
        through the dispatch path. If idle, we set camilla main_volume.
        Nothing is applied while a measurement may hold the fader.

        Boot-time persistence does NOT bump last_used_at — that field
        tracks when the user (or an observed source slider) last
        touched volume. Bumping it on every restart would mask
        truly-stale levels and defeat the idle-reset.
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
            # Make camilla consistent with the boot mode. Every source but
            # Spotify uses camilla as the remembered/audible volume;
            # Spotify carries listening_level on its own protocol
            # surface. Push-mode 0% is the exception: assert
            # Camilla main_mute as the content/music mute guarantee (while a
            # hold defers this write, the observer's first reading does).
            # A held fader is the run's: the reconciler restores a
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
            # Mute state is per-session — clear any persisted pre_mute
            # at boot so a power-cycle wakes us in the unmuted state.
            self._pre_mute_level = None
            self._mute_token = None
            self._persistence.save_mute_state(None, None)
            self._persistence.save_listening_level(
                target_level, mark_user_change=False,
            )
        await self.publish_volume_context()
        return target_level, reason

    # ------------------------------------------------------------------
    # Public API — set / adjust
    # ------------------------------------------------------------------

    async def set_listening_level(self, percent: int) -> int:
        """Set canonical listening_level to `percent` (clamped to 0..100).
        Dispatches to the active source (or camilla, if idle).
        Persists. Returns the level that was actually applied."""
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
        """Bump current level by `delta` (positive = louder), clamped.
        Returns the new level. Refreshes the in-memory level from disk
        first so a recent remote/HTTP write from another process is
        visible — without this, voice "louder" right after a remote
        click would compute from a stale baseline."""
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

        A temporary mute passes its ``restore_level``: it always mutes, fan-in
        hears that level, muted, and the dispatched level is not persisted.
        """
        muted = restore_level is not None or main_mute_for_level(level)
        source = await self.active_source()
        # Fan-in is the immediate TTS stop and does not depend on Camilla
        # being healthy. Publish before touching the final-output backstop.
        await self._publication.publish_intent(
            source,
            level if restore_level is None else restore_level,
            muted=muted,
        )
        # Final-output mute is local and safety-critical; never wait for a
        # Spotify cloud round trip before asserting it.
        if muted:
            await self._carrier.write_main_mute(True, context=context)
        await self._dispatch(level, persist=restore_level is None, source=source)

    async def _mute_locked(self) -> int:
        """Apply mute while ``_mutation`` is already held."""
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
        """Silence the speaker. Saves pre-mute level for unmute.
        Returns the saved (pre-mute) level. Persisted so a later
        unmute on a different coordinator instance (jasper-control
        builds one per HTTP request) can still see it."""
        async with self._mutation():
            saved = await self._mute_locked()
        await self.publish_volume_context(phase="converged")
        return saved

    async def _unmute_locked(self, fallback_level: int = 50) -> int:
        """Apply unmute while ``_mutation`` is already held.

        Every unmute path lands here, so this is the one place the measurement
        refusal has to sit for `unmute`, `set_muted(False)` and a toggle that
        resolves to unmuted.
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
        """Restore pre-mute level (or fallback if no prior mute).
        Returns the restored level."""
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
        """Sync in-memory state with the persistence file. Cheap (~1ms
        sync read of a small JSON file) and called on every public
        operation so cross-process writes (jasper-control via remote)
        don't leave a long-lived coordinator with stale state.

        Refreshes both `listening_level` and `pre_mute_level` — the
        latter so an unmute call on a per-request coordinator can see
        a prior mute() that ran in a different coordinator instance."""
        record = self._persistence.load()
        if record is None:
            return  # A failed read is not a reset: keep this process's state.
        state = VolumeState.from_record(record)
        self._level = state.listening_level
        if self._level > 1:
            self._level_above_floor = self._level
        self._pre_mute_level = state.pre_mute_level
        self._mute_token = state.mute_token

    # ------------------------------------------------------------------
    # Observer hook — called by inbound DBus/HTTP observers when they
    # see a source-side volume change. Updates listening_level if the
    # change isn't an echo of our own outbound write.
    # ------------------------------------------------------------------

    async def observe_source_volume(
        self,
        source: Source,
        native_value: float | int,
        *,
        initial: bool = False,
        move: int | None = None,
    ) -> bool:
        """Inbound observer entrypoint. `native_value` is in the
        source's own units (percent for AirPlay, Spotify and USB sink,
        0-127 for BT). The coordinator converts and updates the
        canonical level if this isn't an echo. ``move`` is how many points
        a phone moved its volume, 0 for a connection's first reading: the
        level then moves by it instead of becoming ``native_value``
        (ADR-0503). Returns True when the
        observation was accepted for the active source and False when
        it was intentionally declined.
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
                # This intentionally precedes own-echo suppression: the first
                # observed zero is the durable barrier that makes a later
                # nonzero observation trustworthy.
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
                if move is not None:
                    level = self._moved_level(level, move)
                    if move <= 0 and level == self._level:
                        return True
                if move is not None and move <= 0 and self.is_muted():
                    # The mute stays; the level it restores follows the phone.
                    self._level = self._pre_mute_level = max(1, level)
                    self._persistence.save_mute_state(self._level, self._mute_token)
                    self._persistence.save_listening_level(self._level)
                    publish_needed = True
                elif level == self._level and self._pre_mute_level is None:
                    publish_needed = await self._sync_observed_carrier(source, level)
                else:
                    await self._accept_user_side_change(source, level)
                    publish_needed = True
        if publish_needed:
            # Camilla/socket reads and IPC happen after releasing the mutation
            # lock; volume commands must not queue behind observability work.
            await self.publish_volume_context()
        return True

    def _moved_level(self, phone_level: int, move: int) -> int:
        """The level after a phone moved ``move`` points to ``phone_level``.
        Only a phone at 0 % takes it below 1 %. See ADR-0503."""
        before = self._level
        from_zero = move == phone_level
        if move == 0 or phone_level == 0:
            level = min(phone_level, before)
        elif from_zero and before and not self.is_muted():
            level = before  # Someone set it while the phone was at 0 %.
        else:
            top = 100
            if from_zero or before <= 1:
                top = min(self._level_above_floor, self._level_before_bottom)
            level = max(min(1, before), min(top, before + move))
        if phone_level:
            self._level_before_bottom = (
                before if level <= 1 < before else REGRESS_SAFE_LOW_PCT
            )
        elif move or before:
            self._level_before_bottom = before
        return level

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
        """A cross-process operation may have held the lease after the
        optimistic check. Revalidate source ownership at the ordering point
        so a queued observation cannot update canonical state after mux has
        moved to another lane."""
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

        Source observers live in jasper-voice while HTTP/accessory mute may
        have landed through jasper-control. Inspect the persisted mute latch
        before interpreting an observation, but preserve the prior cached
        level until `is_recent_cross_process_write` has compared it with
        disk — refreshing early would erase the evidence that another process
        just moved the canonical level.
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
        becomes active. That snapshot predates any proof of user intent and
        must not erase a mute asserted elsewhere."""
        if initial and persisted_pre_mute is not None and not push_mode:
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
        """A push-mode mute writes 0 to the renderer. Its observer will echo
        that value from another process, where the in-memory outbound stamp
        is unavailable. Treat it as confirmation of this exact mute
        transition, not a new 0% edit that destroys the restore level.
        Returns whether a Camilla write landed."""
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
        """mute() persists intent before the slow Spotify push. Until this
        observer has seen zero for the same durable token, a nonzero renderer
        reading can only be the pre-push value (or an ambiguous concurrent
        edit). Mute intent wins that race."""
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
        """Apply an observed source-side level when Camilla is the carrier.

        USB sink observes the host slider/mute switch, but the host
        mixer is not the final speaker-volume carrier; CamillaDSP is.
        So an observation must update both the canonical
        ``listening_level`` and Camilla's ``main_volume``. This is
        deliberately separate from the push-mode guard-clear path used
        by Spotify.
        """
        expected_db = percent_to_db(level)
        expected_mute = main_mute_for_level(level)
        current_db, current_mute = await self._carrier.read_volume_and_mute()
        if converged(expected_db, expected_mute, current_db, current_mute):
            return False
        ok = await self._set_camilla(level)
        log_event(
            logger,
            "volume.observed_carrier_sync",
            # `level` is the volume level — a field name that collides with
            # log_event's reserved level= param, so all fields ride fields=.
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

    # ------------------------------------------------------------------
    # Internal dispatch — picks the right source and pushes
    # ------------------------------------------------------------------

    async def _dispatch(
        self,
        level: int,
        *,
        persist: bool,
        user_change: bool = True,
        source: Source | None = None,
    ) -> None:
        """Push `level` to the active source (or camilla if idle)
        and (optionally) persist. Caller holds the mutation lock. Live user
        calls persist and publish push-mode intent before entering this slow
        actuator path; ``source`` avoids probing the same routing fact twice.

        `user_change` is forwarded to `save_listening_level` —
        determines whether `last_used_at` is bumped. Default True
        for set/adjust/observe paths; False for boot-time restore.

        Camilla volume is normally not touched for a push-mode source
        (Spotify). The exceptions are 0% content mute and degraded
        safety: if the source's own volume write fails, Camilla remains
        a fallback attenuator because every renderer lane still flows
        through it. AirPlay is
        camilla-master: shairport-sync cannot reliably reflect
        receiver-originated AirPlay 2 volume back to iOS/macOS, so JTS
        uses CamillaDSP as the AirPlay speaker-volume surface (ADR-0176);
        the sender's slider reaches us through shairport's volume hook
        (ADR-0206).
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
                # USBSINK and BLUETOOTH are camilla-master like AirPlay; we
                # don't write back to the gadget's mixer or the phone (their
                # sliders are observed-only — see observe_source_volume
                # above, ADR-0281 and ADR-0503).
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
        """The fan-in context snapshot: :meth:`VolumeContextPublication.snapshot`."""
        return await self._publication.snapshot()

    async def publish_volume_context(self, *, phase: str = "snapshot") -> None:
        """Best-effort context update: :meth:`VolumeContextPublication.publish`."""
        await self._publication.publish(phase=phase)

    async def note_measurement_active(self, active: bool) -> None:
        """Pause/resume this process's 1 Hz Camilla drift reconciler and its
        level doors (see :meth:`MeasurementGate.refuse_level_write`)."""
        await self._measurement.note_active(active)

    async def get_camilla_target_db(self) -> float:
        """The absolute camilla.main_volume that should be in effect
        right now, ignoring any active duck. A duck holder releases against
        this so the fader lands at the canonical level regardless of what the
        duck delta was or what other writers did during the session.

        Refreshes from disk before deriving the effective level: jasper-control
        and jasper-voice each cache listening_level in memory, and a stale
        in-process value here would land camilla tens of dB from the user's
        actual intent after a duck."""
        self._refresh_from_disk()
        effective_level = self._effective_level()
        source = await self.active_source()
        return canonical_target_db(
            effective_level, volume_mode(source), self._persisted_main_volume_db(),
        )

    async def maybe_reconcile_camilla(self, source: Source | None = None) -> None:
        """The 1 Hz drift backstop: :meth:`VolumeReconciler.maybe_reconcile_camilla`."""
        await self._reconciler.maybe_reconcile_camilla(source)

    @property
    def reconcile_deferred(self) -> bool:
        """Whether the last reconcile tick stood down for a DSP writer or a
        measurement."""
        return self._reconciler.reconcile_deferred

    async def active_source(self) -> Source:
        """The source whose attenuator carries the level: :func:`audible_source`."""
        return await audible_source(self._backend)

    @property
    def volume_owner(self) -> VolumeOwner:
        """This process's fader owner, for the claim holders that share it.

        Coordinators built without one have separate claim ledgers.
        """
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

    # ------------------------------------------------------------------
    # Source-side dispatchers
    # ------------------------------------------------------------------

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
        # best_effort: remote twist arriving during a 2s camilla restart
        # blip should still update listening_level on disk and persist
        # main_volume_db, even if the actual write didn't land. The
        # next set_volume call (or a source-transition) will re-apply
        # once camilla is back.
        ok = await self._carrier.write_db_with_mute(
            db, context="set_camilla",
        )
        # main_volume IS what the user is controlling in idle. Persist
        # it explicitly so diagnostics and the on-disk schema keep a
        # coherent dB mirror of listening_level.
        self._persistence.save_now(db)
        # No echo prevention for camilla — there's no observer for
        # main_volume changes (no source generates them externally
        # while idle).
        log_event(
            logger,
            "volume.camilla_set",
            # `level` collides with log_event's level= param → fields=.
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
    """The daemon-side assembly (mux, jasper-control): persisted level loaded,
    speaker name and context publisher wired, around the actuators whose
    acquisition differs per process. One-shot readers use
    `load_one_shot_coordinator`."""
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
