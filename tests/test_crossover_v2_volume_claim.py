# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""The volume seam filled: what the adapter owes that the owner does not.
"""

from __future__ import annotations

import logging

import pytest

from jasper.active_speaker.crossover_v2.contracts import MEASURE_KIND_BASELINE
from jasper.active_speaker.crossover_v2.measure_spec import MeasureSpec
from jasper.active_speaker.crossover_v2.volume_claim import (
    MeasurementVolumeClaim,
    OwnerVolumeDoor,
)
from jasper.active_speaker.session_volume_plan import RestoreOutcome
from jasper.audio_resources.volume_owner import ClaimKind, VolumeClaimRefused, VolumeOwner

from tests._log_events import event_fields
from tests.engine_twin import FakeSeams, open_session

HOUSEHOLD_DB = -21.5
MEASUREMENT_DB = -12.5
COMMISSIONING_DB = -6.0


class _Fader:
    """A fader that remembers its writes and can refuse one."""

    def __init__(self, db: float | None = -30.0) -> None:
        self.db = db
        self.writes: list[float] = []
        self.accept = True

    async def set(self, db: float) -> bool:
        self.writes.append(float(db))
        if not self.accept:
            return False
        self.db = float(db)
        return True

    async def get(self) -> float | None:
        return self.db


async def _owner(fader: _Fader) -> VolumeOwner:
    owner = VolumeOwner(
        set_fader_db=lambda db: fader.set(db),
        get_fader_db=lambda: fader.get(),
    )
    assert await owner.declare_household_level_db(HOUSEHOLD_DB) is True
    return owner


async def test_a_release_after_an_acquire_that_raised_gives_nothing_back():
    """The seam calls release on the failure path unconditionally.
    """
    fader = _Fader()
    owner = await _owner(fader)
    fader.accept = False
    claim = MeasurementVolumeClaim(owner)

    with pytest.raises(VolumeClaimRefused):
        await claim.acquire(MEASUREMENT_DB)

    await claim.release()

    assert owner.declared_level_db() == HOUSEHOLD_DB
    assert await claim.prove() is None


async def test_a_second_release_is_a_no_op_and_hands_back_no_stale_handle():
    fader = _Fader()
    owner = await _owner(fader)
    claim = MeasurementVolumeClaim(owner)
    await claim.acquire(MEASUREMENT_DB)

    await claim.release()
    fader.writes.clear()
    await claim.release()

    assert fader.writes == [], "the second release wrote the fader again"
    assert owner.declared_level_db() == HOUSEHOLD_DB
    assert fader.db == HOUSEHOLD_DB


async def test_a_preempted_claim_proves_as_none_rather_than_its_own_level():
    """Rank 1 is shared and rank 2 outranks it, mid-walk.
    """
    fader = _Fader()
    owner = await _owner(fader)
    claim = MeasurementVolumeClaim(owner)
    await claim.acquire(MEASUREMENT_DB)
    assert await claim.prove() == MEASUREMENT_DB

    await owner.acquire_level(ClaimKind.COMMISSIONING, COMMISSIONING_DB)

    assert fader.db == COMMISSIONING_DB
    assert await claim.prove() is None


async def test_a_claim_proves_its_level_while_it_is_the_one_in_effect():
    """Anti-vacuity for the refusals above: proving must be reachable."""
    fader = _Fader()
    owner = await _owner(fader)
    claim = MeasurementVolumeClaim(owner)

    assert await claim.prove() is None, "nothing is proven before an acquire"
    await claim.acquire(MEASUREMENT_DB)

    assert await claim.prove() == MEASUREMENT_DB
    assert fader.db == MEASUREMENT_DB


async def test_a_real_session_drives_the_adapter_through_the_seam():
    """The seam is satisfied by SHAPE, so the proof is the call working.
    """
    fader = _Fader()
    owner = await _owner(fader)
    fakes = FakeSeams().replace(volume=MeasurementVolumeClaim(owner))

    async with open_session(fakes, measurement_level_db=MEASUREMENT_DB) as (
        session, _,
    ):
        assert fader.db == MEASUREMENT_DB, "open() took the claim"
        outcome = await session.measure(MeasureSpec(kind=MEASURE_KIND_BASELINE))

    assert [r["level_db"] for r in fakes.banked] == [MEASUREMENT_DB]
    assert outcome.record_ids != ()
    assert fader.db == HOUSEHOLD_DB, "close() gave the fader back"


# --------------------------------------------------------------------------- #
# the session's ONE claim, and the plan's door onto the same owner
# --------------------------------------------------------------------------- #


def _owner_over(fader: _Fader) -> VolumeOwner:
    return VolumeOwner(set_fader_db=fader.set, get_fader_db=fader.get)


async def test_a_second_acquire_at_the_same_level_is_the_claim_it_already_holds():
    """Two callers, one session, one claim — and no conflict with itself.
    """
    fader = _Fader(HOUSEHOLD_DB)
    claim = MeasurementVolumeClaim(_owner_over(fader))

    await claim.acquire(MEASUREMENT_DB)
    await claim.acquire(MEASUREMENT_DB)

    assert fader.db == MEASUREMENT_DB
    assert await claim.prove() == MEASUREMENT_DB


async def test_a_second_acquire_at_a_DIFFERENT_level_is_refused():
    """One declared level per session. A quiet re-level would hide the defect.
    """
    fader = _Fader(HOUSEHOLD_DB)
    claim = MeasurementVolumeClaim(_owner_over(fader))
    await claim.acquire(MEASUREMENT_DB)

    with pytest.raises(VolumeClaimRefused):
        await claim.acquire(MEASUREMENT_DB - 6.0)

    assert fader.db == MEASUREMENT_DB, "the refused re-level moved nothing"


async def test_another_holders_same_kind_claim_still_conflicts():
    """The rule stays sharp for the holders it is actually about.
    """
    fader = _Fader(HOUSEHOLD_DB)
    owner = _owner_over(fader)
    await owner.acquire_level(ClaimKind.SESSION_MEASUREMENT, -9.0)
    claim = MeasurementVolumeClaim(owner)

    with pytest.raises(VolumeClaimRefused) as caught:
        await claim.acquire(MEASUREMENT_DB)

    assert "session_measurement" in str(caught.value)


@pytest.mark.parametrize(
    ("case", "expected_reason"),
    [
        ("conflict", "VolumeClaimConflict"),
        ("unconfirmed_write", "VolumeClaimRefused"),
    ],
)
async def test_the_door_separates_a_conflict_from_an_unconfirmed_write(
    case, expected_reason, caplog,
):
    """F2's honest surfacing: a reasoned refusal, never a bare failure.
    """
    fader = _Fader(HOUSEHOLD_DB)
    owner = _owner_over(fader)
    if case == "conflict":
        await owner.acquire_level(ClaimKind.SESSION_MEASUREMENT, -9.0)
    else:
        fader.accept = False
    door = OwnerVolumeDoor(
        owner, read_fader=fader.get, claim=MeasurementVolumeClaim(owner),
    )

    with caplog.at_level(logging.ERROR):
        established = await door.establish_measurement_level_db(MEASUREMENT_DB)

    assert established is False, "a refused claim is not an established level"
    fields = event_fields(caplog, "correction.session_volume_claim_refused")
    assert fields["reason"] == expected_reason
    assert fields["kind"] == "session_measurement"


async def test_a_door_with_no_claim_cannot_establish_and_says_so():
    """The three out-of-runner drains bind the restore leg alone."""
    fader = _Fader(HOUSEHOLD_DB)
    door = OwnerVolumeDoor(_owner_over(fader), read_fader=fader.get)

    assert await door.establish_measurement_level_db(MEASUREMENT_DB) is False
    assert fader.db == HOUSEHOLD_DB


async def test_the_doors_restore_refuses_a_declaration_the_fader_did_not_take():
    """THE C3 RULING, at the door: declare_ok AND the fader actually landed.
    """
    fader = _Fader(HOUSEHOLD_DB)
    owner = _owner_over(fader)
    await owner.declare_household_level_db(HOUSEHOLD_DB)
    # A commissioning claim outranks the household level and holds the fader.
    await owner.acquire_level(ClaimKind.COMMISSIONING, MEASUREMENT_DB)
    door = OwnerVolumeDoor(owner, read_fader=fader.get)

    declared_alone = await owner.declare_household_level_db(HOUSEHOLD_DB)
    restored = await door.restore_household_level_db(HOUSEHOLD_DB)

    assert declared_alone is True, "the owner defers, and says its intent stands"
    assert fader.db == MEASUREMENT_DB, "the deferral wrote nothing"
    assert restored is RestoreOutcome.DEFERRED, (
        "the DOOR answers for the fader — and a deferral is its own answer, "
        "not a failed write the ladder should walk past"
    )


async def test_the_ladder_stops_on_a_deferral_and_leaves_the_exact_level_standing():
    """B1+B2, as one pin: ONE surviving owner, a real live claim, no clobber.
    """
    from jasper.active_speaker.session_volume_plan import (
        SessionVolumeOpenResult,
        SessionVolumePlan,
        SessionVolumeRestoreResult,
    )

    fader = _Fader(HOUSEHOLD_DB)
    owner = _owner_over(fader)
    await owner.declare_household_level_db(HOUSEHOLD_DB)

    # Production's order: the plan snapshots the household level and writes its
    # durable intent, and only THEN does the claim move the fader — so the
    # snapshot is the household level, not the measurement one.
    session_claim = MeasurementVolumeClaim(owner)
    plan = SessionVolumePlan()
    opened = await plan.open(
        MEASUREMENT_DB,
        OwnerVolumeDoor(owner, read_fader=fader.get, claim=session_claim),
    )
    assert opened is SessionVolumeOpenResult.OPENED
    # A live measurement session now holds the fader, exactly as the wall-clock
    # ceiling finds it when it fires on a slow-but-alive positioner.
    assert fader.db == MEASUREMENT_DB

    # The out-of-runner drain: no claim of its own, which is the whole shape.
    drained = await plan.close(OwnerVolumeDoor(owner, read_fader=fader.get))

    assert drained is SessionVolumeRestoreResult.DEFERRED, (
        "a deferral is not a failed write and must not walk the ladder"
    )
    assert owner.declared_level_db() == MEASUREMENT_DB, (
        "the session's claim still outranks the household level"
    )
    assert plan.unresolved_volume_safety is None, "nothing to recover from"
    assert plan.needs_recovery is False, "no recovery screen for a live session"
    assert fader.db == MEASUREMENT_DB, "the drain moved a fader it does not own"

    # And the standing household level is still the EXACT original, so the
    # release lands there rather than on the emergency floor.
    await session_claim.release()
    assert fader.db == HOUSEHOLD_DB, (
        "the losing rung replaced the winning declaration — the speaker came "
        "back to the emergency floor instead of the household level"
    )
