# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import asyncio
import logging
import threading

import pytest

from jasper.camilla.volume_latch import READBACK_TOLERANCE_DB
from jasper.camilla.volume_owner import (
    ClaimKind,
    VolumeClaimConflict,
    VolumeClaimRefused,
    VolumeOwner,
    holding,
    install_volume_owner,
    volume_owner,
)
from tests._log_events import event_fields

from tests._async_wait import DEFAULT_SIGNAL_TIMEOUT_S, wait_signalled

HOUSEHOLD_DB = -21.212124
MEASUREMENT_DB = -12.5
MEASUREMENT, COMMISSIONING = ClaimKind.SESSION_MEASUREMENT, ClaimKind.COMMISSIONING


class _DoorRaised(Exception):
    """An error that the fail-closed set does not name."""


class _Fader:
    """A fader that keeps every write, and can refuse, lie or stop short."""

    def __init__(self) -> None:
        self.db: float | None = -30.0
        self.writes: list[float] = []
        self.accept = True
        self.lies = False
        self.ceiling = 0.0
        self.read_error: Exception | None = None
        self.write_error: Exception | None = None

    async def set(self, db: float) -> bool:
        self.writes.append(float(db))
        if self.write_error:
            raise self.write_error
        if self.accept and not self.lies:
            self.db = min(float(db), self.ceiling)
        return self.accept

    async def get(self) -> float | None:
        if self.read_error:
            raise self.read_error
        return self.db


def _owner(fader: _Fader) -> VolumeOwner:
    # Looked up at each call, so that a test can change a door in flight.
    return VolumeOwner(set_fader_db=lambda db: fader.set(db), get_fader_db=lambda: fader.get())


@pytest.fixture
async def box():
    """An owner whose household level is declared, and its fader."""
    fader = _Fader()
    owner = _owner(fader)
    assert await owner.declare_household_level_db(HOUSEHOLD_DB) is True
    assert fader.writes == [HOUSEHOLD_DB]
    fader.writes.clear()
    return owner, fader


# --- who has the fader -------------------------------------------------------------


@pytest.mark.parametrize("kind", [MEASUREMENT, COMMISSIONING])
@pytest.mark.parametrize("level", [MEASUREMENT_DB, -60.0])
@pytest.mark.parametrize("declared", [None, -30.0, -3.0])
async def test_a_claim_holds_the_fader_and_gives_back_the_household_level(box, kind, level, declared):
    """A household change during a claim is kept for the release, and makes no
    write: that would move the level in the middle of a measurement."""
    owner, fader = box
    claim = await owner.acquire_level(kind, level)
    assert (owner.declared_level_db(), fader.db, fader.writes) == (level, level, [level])
    if declared is not None:
        assert await owner.declare_household_level_db(declared) is True
    assert (owner.declared_level_db(), fader.db, fader.writes) == (level, level, [level])

    await owner.release(claim)
    household = HOUSEHOLD_DB if declared is None else declared
    # Outright, and not held down to where the fader was.
    assert (owner.declared_level_db(), fader.db, fader.writes) == (household, household, [level, household])
    await owner.release(claim)
    assert len(fader.writes) == 2


async def test_commissioning_ranks_above_a_measurement(box):
    owner, fader = box
    measurement = await owner.acquire_level(MEASUREMENT, MEASUREMENT_DB)
    commissioning = await owner.acquire_level(COMMISSIONING, -6.0)
    assert owner.declared_level_db() == -6.0
    assert await owner.prove(measurement) is None
    await owner.release(commissioning)
    assert owner.declared_level_db() == fader.db == MEASUREMENT_DB


async def test_a_claim_recorded_under_a_higher_one_is_held_without_writing(box):
    owner, fader = box
    await owner.acquire_level(COMMISSIONING, -6.0)
    fader.db, fader.accept = -20.0, False
    fader.writes.clear()
    claim = await owner.acquire_level(MEASUREMENT, -12.0)
    assert owner.holds(claim)
    assert (owner.declared_level_db(), fader.writes) == (-6.0, [])


async def test_a_second_claim_of_one_kind_is_refused_not_stacked(box):
    owner, _fader = box
    await owner.acquire_level(MEASUREMENT, MEASUREMENT_DB)
    with pytest.raises(VolumeClaimConflict):
        await owner.acquire_level(MEASUREMENT, -9.0)
    assert owner.declared_level_db() == MEASUREMENT_DB


@pytest.mark.parametrize(("kind", "level"), [
    (ClaimKind.HOUSEHOLD, -10.0), (MEASUREMENT, float("nan")), (MEASUREMENT, float("inf")), (MEASUREMENT, "loud"),
    # As a number True is 1.0: above the ceiling.
    (MEASUREMENT, True)])
async def test_a_level_the_owner_cannot_arbitrate_is_refused(box, kind, level):
    owner, fader = box
    with pytest.raises(VolumeClaimRefused):
        await owner.acquire_level(kind, level)
    assert (owner.declared_level_db(), fader.writes) == (HOUSEHOLD_DB, [])


# --- the proof that a capture is banked on --------------------------------------------


@pytest.mark.parametrize(("off_by", "proven"), [
    (0.0, True), (-0.8 * READBACK_TOLERANCE_DB, True), (-2 * READBACK_TOLERANCE_DB, False),
    (2 * READBACK_TOLERANCE_DB, False)])
async def test_prove_answers_only_inside_the_one_confirm_tolerance(box, off_by, proven):
    owner, fader = box
    claim = await owner.acquire_level(MEASUREMENT, MEASUREMENT_DB)
    fader.db = MEASUREMENT_DB + off_by
    assert await owner.prove(claim) == (fader.db if proven else None)


@pytest.mark.parametrize(("spoil", "result", "observed"), [
    (None, "held", "-12.500000"),
    ("release", "unheld", "-21.212124"),
    ("outrank", "preempted", "-6.000000"),
    ("drift", "refused", "-9.000000"),
    # An empty reading is the one sign that the fader could not be read (#2085).
    ("unreadable", "refused", ""),
    ("raises", "refused", ""),
])
async def test_each_proof_says_that_it_ran_and_what_it_saw(box, caplog, spoil, result, observed):
    owner, fader = box
    claim = await owner.acquire_level(MEASUREMENT, MEASUREMENT_DB)
    if spoil == "release":
        await owner.release(claim)
    elif spoil == "outrank":
        await owner.acquire_level(COMMISSIONING, -6.0)
    elif spoil == "drift":
        fader.db = -9.0
    elif spoil == "unreadable":
        fader.db = None
    elif spoil == "raises":
        fader.read_error = RuntimeError("fader unreachable")
    with caplog.at_level(logging.INFO, logger="jasper.camilla.volume_owner"):
        assert (await owner.prove(claim) is not None) is (spoil is None)
    fields = event_fields(caplog, "volume.claim_proof")
    assert (fields["result"], fields["observed_db"]) == (result, observed)


# --- a write that cannot be confirmed ---------------------------------------------------


@pytest.mark.parametrize(("fault", "error"), [
    ({"accept": False}, VolumeClaimRefused),
    # A setter that says yes and moves nothing.
    ({"lies": True}, VolumeClaimRefused),
    # The write lands lower than it was asked to.
    ({"ceiling": -18.0}, VolumeClaimRefused),
    ({"write_error": _DoorRaised()}, _DoorRaised),
], ids=["refuses", "lies", "stops-short", "raises"])
async def test_a_claim_that_was_not_established_is_not_held(box, fault, error):
    owner, fader = box
    vars(fader).update(fault)
    with pytest.raises(error):
        await owner.acquire_level(MEASUREMENT, MEASUREMENT_DB)
    assert (owner.declared_level_db(), fader.db) == (HOUSEHOLD_DB, HOUSEHOLD_DB)
    vars(fader).update(vars(_Fader()), db=HOUSEHOLD_DB)
    assert await owner.acquire_level(MEASUREMENT, MEASUREMENT_DB)


@pytest.mark.parametrize("fault", [{"accept": False}, {"lies": True}], ids=["refuses", "lies"])
async def test_a_household_declaration_that_cannot_be_confirmed_says_so(box, fault):
    owner, fader = box
    vars(fader).update(fault)
    assert await owner.declare_household_level_db(-30.0) is False
    # It stands, and the next arbitration writes it again.
    assert owner.declared_level_db() == -30.0


@pytest.mark.parametrize(("drift", "writes"), [(0.0, []), (-9.0, [HOUSEHOLD_DB])])
async def test_only_a_fader_that_is_not_at_its_level_is_written(box, drift, writes):
    """CamillaDSP ramps a repeated write; a fader that drifted still gets one."""
    owner, fader = box
    fader.db = HOUSEHOLD_DB + drift
    assert await owner.declare_household_level_db(HOUSEHOLD_DB) is True
    assert (fader.writes, fader.db) == (writes, HOUSEHOLD_DB)


# --- the owner of the process ----------------------------------------------------------------


@pytest.mark.parametrize("_run", [1, 2])
async def test_a_process_has_one_owner_and_none_until_it_installs_one(box, _run):
    # The second run also proves that no test leaves its owner behind.
    assert volume_owner() is None
    owner, fader = box
    install_volume_owner(_owner(_Fader()))
    install_volume_owner(owner)
    assert volume_owner() is owner
    claim = await volume_owner().acquire_level(MEASUREMENT, MEASUREMENT_DB)
    assert fader.db == MEASUREMENT_DB
    await volume_owner().release(claim)
    assert fader.db == HOUSEHOLD_DB
    if _run == 1:
        install_volume_owner(None)
        assert volume_owner() is None


def test_request_threads_on_their_own_event_loops_share_one_owner():
    """jasper-web runs each request's ``asyncio.run`` on its own thread."""
    fader = _Fader()
    owner = _owner(fader)
    asyncio.run(owner.declare_household_level_db(HOUSEHOLD_DB))
    claim_writing, declaring = threading.Event(), threading.Event()
    set_fader = fader.set

    async def held_write(db):
        if not claim_writing.is_set():
            claim_writing.set()
            while not declaring.is_set():
                await asyncio.sleep(0.005)
            # Long enough for the other loop to reach the owner and wait.
            await asyncio.sleep(0.1)
        return await set_fader(db)

    fader.set = held_write
    claims, errors = [], []

    async def commission():
        claims.append(await owner.acquire_level(COMMISSIONING, -24.0))
        await owner.release(claims[0])

    async def declare():
        declaring.set()
        assert await owner.declare_household_level_db(-30.0) is True

    def request(handler):
        try:
            asyncio.run(handler())
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=request, args=(handler,), daemon=True) for handler in (commission, declare)]
    threads[0].start()
    assert claim_writing.wait(DEFAULT_SIGNAL_TIMEOUT_S)
    threads[1].start()
    for thread in threads:
        thread.join(DEFAULT_SIGNAL_TIMEOUT_S)

    assert ([thread.is_alive() for thread in threads], errors) == ([False, False], [])
    assert not owner.holds(claims[0])
    assert owner.declared_level_db() == fader.db == -30.0


# --- a claim that moves -------------------------------------------------------------------------


async def test_relevel_moves_a_held_claim_in_one_write(box):
    """The slider of the floor tone: the claim outlives the level it began at."""
    owner, fader = box
    claim = await owner.acquire_level(COMMISSIONING, -24.0)
    fader.writes.clear()
    moved = await owner.relevel(claim, -36.0)
    assert (fader.writes, owner.declared_level_db()) == ([-36.0], -36.0)
    assert (owner.holds(moved), owner.holds(claim)) == (True, False)
    await owner.release(moved)
    assert fader.db == HOUSEHOLD_DB
    with pytest.raises(VolumeClaimRefused):
        await owner.relevel(moved, -36.0)


@pytest.mark.parametrize(("held", "asked"), [(-24.0, -12.0), (-24.0, -36.0), (-40.0, -0.5), (-5.0, -60.0)])
async def test_an_unconfirmed_relevel_never_raises_the_effective_level(box, held, asked):
    """It keeps the claim: to give it back could raise a tone that plays now."""
    owner, fader = box
    claim = await owner.acquire_level(COMMISSIONING, held)
    fader.ceiling = min(held, asked) - 1.0
    with pytest.raises(VolumeClaimRefused):
        await owner.relevel(claim, asked)
    assert fader.db <= held
    assert (owner.declared_level_db(), owner.holds(claim)) == (held, True)
    await owner.release(claim)
    assert owner.declared_level_db() == HOUSEHOLD_DB


@pytest.mark.parametrize("failure", ["cancel", "io"])
async def test_interrupted_relevel_retains_the_callers_claim(box, failure):
    owner, fader = box
    claim = await owner.acquire_level(COMMISSIONING, -24.0)
    fader.writes.clear()
    entered = asyncio.Event()
    original_set = fader.set

    async def interrupted_set(db):
        await original_set(db)
        entered.set()
        if failure == "io":
            raise _DoorRaised()
        await asyncio.Event().wait()

    fader.set = interrupted_set
    move = asyncio.create_task(owner.relevel(claim, -36.0))
    await wait_signalled(entered, "relevel write entered", producer=move)
    if failure == "cancel":
        move.cancel()
    with pytest.raises(asyncio.CancelledError if failure == "cancel" else _DoorRaised):
        await move
    assert (owner.holds(claim), owner.declared_level_db(), fader.writes) == (True, -24.0, [-36.0])
    fader.set = original_set
    await owner.release(claim)
    assert (owner.holds(claim), fader.db) == (False, HOUSEHOLD_DB)


async def test_a_waiter_that_is_cancelled_leaves_no_lock_behind():
    """A lock left behind would block every later claim, with the fader where it is."""
    lock = threading.Lock()

    async def take() -> None:
        async with holding(lock):
            pass

    async with holding(lock):
        waiter = asyncio.create_task(take())
        await asyncio.sleep(0.05)
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter

    await asyncio.wait_for(take(), timeout=2.0)
