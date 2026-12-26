# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""The one owner of CamillaDSP's main fader level: three ranked claims.

A claim declares a LEVEL, an absolute dB the fader should read. The kinds are
totally ordered **household < session-measurement < commissioning**, and the
highest-ranked claim held is *the level in effect*. A claim held under a higher
one is **recorded and not written**, and a release restores the next level
OUTRIGHT, never clamped to the fader's reading. The graph-swap duck is not a
claim here (ADR-0375).

The 0 dB ceiling is NOT this module's: ``devices.volume_limit`` stays ``0.0``
and ``jasper.camilla.client._coerce_main_volume_db`` clamps every positive
write, the owner's included. The owner refuses only *non-finite* numbers.

The injected doors must not raise a transport error
(:data:`~jasper.camilla.volume_latch.FADER_IO_ERRORS`). A claim's ledger entry
unwinds on ANY escape, so a holder that breaks the contract loses its claim
rather than stranding one.

In-memory, per process: durable volume-safety state belongs to the claim
holders, and cross-daemon ordering to the leases that provide it.
"""

from __future__ import annotations

import asyncio
import itertools
import logging
import threading
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass
from enum import Enum
from typing import Any, AsyncIterator, Awaitable, Callable

from jasper.camilla.volume_latch import (
    FADER_IO_ERRORS,
    READBACK_TOLERANCE_DB,
    fader_matches,
    read_fader_db,
    set_and_confirm_volume,
)
from jasper.platform.json_fields import require_finite
from jasper.platform.log_event import log_event

logger = logging.getLogger("jasper.volume_owner")

__all__ = [
    "ClaimKind",
    "VolumeClaimConflict",
    "VolumeClaimHandle",
    "VolumeClaimRefused",
    "VolumeOwner",
    "holding",
    "install_volume_owner",
    "volume_owner",
]

SetFaderDb = Callable[[float], Awaitable[Any]]
GetFaderDb = Callable[[], Awaitable[Any]]

#: A release that waited longer than this (seconds) for the owner's lock is
#: disclosed: until it lands, the fader holds the level being given up. An
#: acquire can hold the lock across a fader round-trip, bounded by
#: ``CamillaController``'s 5 s attempt budget and its one retry.
#: **Removal condition:** delete when no owner operation can.
RELEASE_WAIT_DISCLOSE_S = 1.0

# Only a contended acquire sleeps, so this latency is paid only under contention.
_LOCK_POLL_S = 0.01


class ClaimKind(Enum):
    HOUSEHOLD = "household"
    SESSION_MEASUREMENT = "session_measurement"
    COMMISSIONING = "commissioning"


_LEVEL_RANK: dict[ClaimKind, int] = {
    ClaimKind.HOUSEHOLD: 0,
    ClaimKind.SESSION_MEASUREMENT: 1,
    ClaimKind.COMMISSIONING: 2,
}


class VolumeClaimRefused(RuntimeError):
    """A claim could not be established, so the caller does not hold one."""


class VolumeClaimConflict(VolumeClaimRefused):
    """A second level claim of the same kind — two seats for one truth."""


@dataclass(frozen=True)
class VolumeClaimHandle:
    """What a holder gets back, and hands to :meth:`VolumeOwner.release`."""

    kind: ClaimKind
    token: int
    level_db: float


def _finite(value: Any, what: str) -> float:
    """A finite dB number, or a refusal. A ``bool`` is not a level: read as
    ``1.0`` it would be a POSITIVE level the 0 dB ceiling can never carry.
    """
    return require_finite(value, field=what, error=VolumeClaimRefused)


def _fmt_db(value: float | None) -> str:
    """A dB field for a log line, EMPTY when there is no number: an absent
    number must never render as one.
    """
    return "" if value is None else f"{value:.6f}"


@asynccontextmanager
async def holding(lock: threading.Lock) -> AsyncIterator[None]:
    """Hold ``lock`` from any thread's event loop.

    Polls instead of parking a worker thread on ``acquire``: a task cancelled
    while parked there leaves the worker holding a lock nobody will release.
    """
    while not lock.acquire(blocking=False):
        await asyncio.sleep(_LOCK_POLL_S)
    try:
        yield
    finally:
        lock.release()


class VolumeOwner:
    """The process's fader level claims, arbitrated by rank.

    In production the doors are ``CamillaController.set_volume_db`` and
    ``.get_volume_db`` bound with ``best_effort=True``, so every write passes
    ``_coerce_main_volume_db``'s clamp. They are injected because
    ``jasper.camilla.client`` imports this module.
    """

    def __init__(
        self,
        *,
        set_fader_db: SetFaderDb,
        get_fader_db: GetFaderDb,
    ) -> None:
        self._set_fader_db = set_fader_db
        self._get_fader_db = get_fader_db
        self._claims: dict[int, VolumeClaimHandle] = {}
        self._tokens = itertools.count(1)
        # Not an asyncio.Lock, which binds to one event loop: jasper-web
        # shares the registered owner across request threads, each running
        # its own asyncio.run.
        self._lock = threading.Lock()

    def declared_level_db(self) -> float | None:
        """The level in effect: the highest-ranked claim held, or ``None`` with
        no claim at all."""
        top = self._top_level_claim()
        return None if top is None else top.level_db

    def holds(self, handle: VolumeClaimHandle) -> bool:
        return self._claims.get(handle.token) == handle

    async def acquire_level(
        self, kind: ClaimKind, level_db: float,
    ) -> VolumeClaimHandle:
        """Take a LEVEL claim at ``level_db``, set the fader, and confirm it.

        Fail-closed: an unconfirmable write raises :class:`VolumeClaimRefused`,
        because nothing may be admitted against a level that could not be
        established. The claim is unwound on EVERY exit that is not a completed
        take. A claim outranked by the one in effect is recorded and writes
        nothing. The household level goes through
        :meth:`declare_household_level_db`.
        """
        if kind is ClaimKind.HOUSEHOLD:
            raise VolumeClaimRefused(
                "the household level is declared, not acquired"
            )
        target = _finite(level_db, "level_db")
        async with holding(self._lock):
            if any(claim.kind is kind for claim in self._claims.values()):
                raise VolumeClaimConflict(
                    f"a {kind.value} level claim is already held"
                )
            handle = VolumeClaimHandle(
                kind=kind, token=next(self._tokens), level_db=target,
            )
            taken = False
            try:
                taken = await self._establish(
                    handle, context=f"acquire:{kind.value}",
                )
                if not taken:
                    raise VolumeClaimRefused(
                        f"could not establish {target:.6f} dB for {kind.value}"
                    )
                return handle
            finally:
                if not taken:
                    await self._unwind(
                        handle, context=f"acquire_failed:{kind.value}",
                    )

    async def declare_household_level_db(self, level_db: float) -> bool:
        """The standing claim: what the speaker plays at when nothing else has it.

        A declaration replaces the household level and never stacks. Under a
        measurement or commissioning claim it is recorded only, and becomes
        what that claim's release lands on.

        Returns whether the owner's intent is in effect: a confirmed write, or
        a deferral to a higher-ranked claim. After ``False`` the declaration
        still stands, and the next arbitration writes it again.
        """
        target = _finite(level_db, "level_db")
        async with holding(self._lock):
            previous = self.declared_level_db()
            for token, claim in list(self._claims.items()):
                if claim.kind is ClaimKind.HOUSEHOLD:
                    del self._claims[token]
            handle = VolumeClaimHandle(
                kind=ClaimKind.HOUSEHOLD,
                token=next(self._tokens),
                level_db=target,
            )
            if await self._establish(handle, context="declare:household"):
                return True
            # The owner now names a level the fader does not carry, and the
            # next release lands on it. Disclosed, not rolled back: restoring
            # a level nobody asked for would be the quieter mistake, not the
            # smaller one.
            log_event(
                logger,
                "volume.household_declare_unconfirmed",
                level=logging.WARNING,
                declared_db=f"{target:.6f}",
                previous_db=_fmt_db(previous),
            )
            return False

    async def relevel(
        self, handle: VolumeClaimHandle, level_db: float,
    ) -> VolumeClaimHandle:
        """Replace a held level in one settle and return its new handle.

        A failed move retains the original handle without another fader write:
        releasing to household volume could raise a live tone. The physical
        level may have moved before confirmation failed.
        """
        target = _finite(level_db, "level_db")
        async with holding(self._lock):
            if self._claims.get(handle.token) != handle:
                raise VolumeClaimRefused("that claim is no longer held")
            del self._claims[handle.token]
            moved = VolumeClaimHandle(
                kind=handle.kind, token=next(self._tokens), level_db=target,
            )
            established = False
            try:
                established = await self._establish(
                    moved, context=f"relevel:{handle.kind.value}",
                )
                if not established:
                    raise VolumeClaimRefused(
                        f"could not establish {target:.6f} dB for "
                        f"{handle.kind.value}; the claim is held at "
                        f"{handle.level_db:.6f} dB"
                    )
                return moved
            finally:
                if not established:
                    self._claims.pop(moved.token, None)
                    self._claims[handle.token] = handle
                    log_event(
                        logger, "volume.relevel_unconfirmed", level=logging.ERROR,
                        kind=handle.kind.value, requested_db=f"{target:.6f}",
                        held_db=f"{handle.level_db:.6f}",
                    )

    async def _establish(
        self, handle: VolumeClaimHandle, *, context: str,
    ) -> bool:
        """Seat ``handle`` and settle the fader. Caller holds the lock.

        ``True`` also covers an outranked claim: it is in effect the moment it
        is RECORDED, so it is never refused for a write it never wanted. On
        failure the ledger KEEPS ``handle``, for the caller to give back.
        """
        self._claims[handle.token] = handle
        if self._top_level_claim() is not handle:
            return True
        return await self._apply(context=context)

    async def _unwind(
        self, handle: VolumeClaimHandle, *, context: str,
    ) -> None:
        """Take a half-taken claim out of the ledger and hand the fader back.

        Runs on EVERY incomplete acquire, a raise from the injected door
        included (``CamillaUnavailable`` is not in
        :data:`~jasper.camilla.volume_latch.FADER_IO_ERRORS`). The pop is
        synchronous and comes first, so the ledger is right even if the
        best-effort fader hand-back is cancelled. The hand-back must never mask
        the exception being unwound.
        """
        self._claims.pop(handle.token, None)
        try:
            await self._apply(context=context)
        except FADER_IO_ERRORS:
            log_event(
                logger,
                "volume.claim_unwind_incomplete",
                level=logging.WARNING,
                context=context,
                kind=handle.kind.value,
            )

    async def release(self, handle: VolumeClaimHandle) -> None:
        """Give a claim back. Idempotent, and a no-op against nothing held, so
        a holder may call it on every path out."""
        waited_from = time.monotonic()
        async with holding(self._lock):
            waited_s = time.monotonic() - waited_from
            if waited_s > RELEASE_WAIT_DISCLOSE_S:
                log_event(
                    logger,
                    "volume.claim_release_waited",
                    level=logging.WARNING,
                    kind=handle.kind.value,
                    waited_s=f"{waited_s:.3f}",
                )
            if self._claims.get(handle.token) != handle:
                return
            del self._claims[handle.token]
            reference = self.declared_level_db()
            if reference is None:
                await self._disclose_release_without_level(handle)
                return
            await self._settle(
                reference, context=f"release:{handle.kind.value}",
            )

    async def prove(self, handle: VolumeClaimHandle) -> float | None:
        """The fader reading, but only when it AGREES with this claim's level.

        ``None`` (released, preempted, unreadable or drifted) refuses to BANK a
        capture; it never refuses to play the stimulus or to try again. Never
        gated on a diagnostics flag (ADR-0009): the excitation-safety ledger
        admitted the program against the declared level.

        The read comes before any verdict, so ``observed_db`` is a real
        observation on every line. The lock covers the whole body, so no claim
        change lands between the reading and the verdict.
        """
        async with holding(self._lock):
            expected = handle.level_db
            observed = await self._read()
            if self._claims.get(handle.token) != handle:
                result = "unheld"
            elif self._top_level_claim() is not handle:
                result = "preempted"
            elif not fader_matches(
                observed, expected, tolerance_db=READBACK_TOLERANCE_DB,
            ):
                result = "refused"
            else:
                self._disclose(handle, result="held", observed=observed)
                return observed
            self._disclose(handle, result=result, observed=observed)
            return None

    def _top_level_claim(self) -> VolumeClaimHandle | None:
        return max(
            self._claims.values(),
            key=lambda c: (_LEVEL_RANK[c.kind], c.token),
            default=None,
        )

    async def _apply(self, *, context: str) -> bool:
        """Settle the fader on the level in effect. No level writes nothing."""
        target = self.declared_level_db()
        if target is None:
            return True
        return await self._settle(target, context=context)

    async def _settle(self, target_db: float, *, context: str) -> bool:
        """Put the fader on ``target_db`` and prove it, writing only if needed.

        Every claim change re-derives the whole target, and CamillaDSP ramps a
        repeated write over 400 ms, so read first. The read also repairs a
        fader that drifted off an unchanged level.
        """
        target = float(target_db)
        if fader_matches(
            await self._read(), target, tolerance_db=READBACK_TOLERANCE_DB,
        ):
            return True
        confirmed = await set_and_confirm_volume(
            target,
            self._set_fader_db,
            self._get_fader_db,
            tolerance_db=READBACK_TOLERANCE_DB,
        )
        if not confirmed:
            log_event(
                logger,
                "volume.claim_write_unconfirmed",
                level=logging.WARNING,
                context=context,
                target_db=f"{target:.6f}",
            )
        return confirmed

    async def _read(self) -> float | None:
        return await read_fader_db(self._get_fader_db)

    async def _disclose_release_without_level(
        self, handle: VolumeClaimHandle,
    ) -> None:
        """A claim came back and nothing declares where the fader belongs:
        write nothing, but state the reading, so a fader parked far from
        anything does not go unnoticed.
        """
        observed = await self._read()
        log_event(
            logger,
            "volume.claim_released_without_level",
            level=logging.WARNING,
            kind=handle.kind.value,
            observed_db=_fmt_db(observed),
        )

    def _disclose(
        self,
        handle: VolumeClaimHandle,
        *,
        result: str,
        observed: float | None,
    ) -> None:
        """One proof line per answer. ``result=held`` is logged too: otherwise a
        missing refusal looks like a proof that never ran. ``observed_db`` is
        EMPTY only when the fader could not be read.
        """
        expected = handle.level_db
        log_event(
            logger,
            "volume.claim_proof",
            level=logging.INFO if result == "held" else logging.WARNING,
            result=result,
            kind=handle.kind.value,
            expected_db=_fmt_db(expected),
            observed_db=_fmt_db(observed),
            tolerance_db=f"{READBACK_TOLERANCE_DB:.6f}",
        )


_process_owner: VolumeOwner | None = None


def install_volume_owner(owner: VolumeOwner | None) -> None:
    """Register this process's fader owner. ``None`` clears it.

    The registration is THE owner for its process: a process that registers
    must not construct a second one, and a process that injects its
    coordinator's owner registers the same instance. It serves holders with
    nothing to inject from, such as a socket-activated wizard's handlers.
    """
    global _process_owner
    _process_owner = owner


def volume_owner() -> VolumeOwner | None:
    """This process's fader owner, or ``None`` where none was registered.
    Building one on the spot would make it the second one over the fader."""
    return _process_owner
