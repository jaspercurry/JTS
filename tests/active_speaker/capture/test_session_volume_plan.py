# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Session-scoped fixed measurement volume and its fail-closed latch."""
from __future__ import annotations

import asyncio
import json

import pytest

from jasper.active_speaker.declaration.driver_safety import compute_driver_safety_profile
from jasper.active_speaker.declaration.excitation_limits import resolve_driver_excitation_ceilings
from jasper.active_speaker.declaration.driver_targets import active_driver_targets
from jasper.active_speaker.capture.session_volume import (
    DEFAULT_WALL_CLOCK_CEILING_S,
    RestoreOutcome,
    MAX_WALL_CLOCK_CEILING_S,
    SessionVolumeOpenResult,
    SessionVolumePlan,
    SessionVolumePlanError,
    SessionVolumeRestoreResult,
)
from tests.active_speaker_fixtures import mono_output_topology
from tests.conftest import owner_door
from tests._log_events import event_fields


def _profile_and_targets(*, woofer_peak: float = -30.0, tweeter_peak: float = -70.0,
                         sensitivities: dict | None = None):
    topology = mono_output_topology()

    def _driver(target_id, role, peak, required):
        return {
            "target_id": target_id,
            "role": role,
            "model": f"model-{role}",
            **({"sensitivity_db_2v83_1m": sensitivities[role]} if role in (sensitivities or {}) else {}),
            "hard_excitation_band_hz": [500, 20_000],
            "measurement_band_hz": [500, 10_000],
            # #2603: the tweeter declares its low limit once; its hard floor and
            # protective high-pass derive from it.
            **({"recommended_highpass_hz": 1500} if role == "tweeter" else {}),
            "level_duration_limits": {
                # ``None`` omits the key: this maker publishes no level limit.
                **({} if peak is None else {"max_effective_peak_dbfs": peak}),
                "max_sweep_duration_s": 6,
            },
            "required_protection_filters": required,
            "cabinet": {
                "enclosure_kind": "sealed",
                "radiator_count": 1,
                **({"baffle_width_mm": 210} if role == "woofer" else {}),
            },
        }

    settings = {
        "drivers": [
            _driver(
                "mono:woofer",
                "woofer",
                woofer_peak,
                [{"kind": "lowpass", "cutoff_hz": 3000, "minimum_slope_db_per_octave": 24}],
            ),
            _driver(
                "mono:tweeter",
                "tweeter",
                tweeter_peak,
                [{"kind": "highpass", "cutoff_hz": 5000, "minimum_slope_db_per_octave": 24}],
            ),
        ],
        "crossover_candidates": [],
    }
    profile = compute_driver_safety_profile(
        topology,
        manual_settings=settings,
        driver_research=None,
    )
    targets = {t["role"]: t["target_fingerprint"] for t in active_driver_targets(topology)}
    return profile, targets


class FakeVolume:
    """Records set/get ordering; confirms only the listed targets (else drifts)."""

    def __init__(self, *, initial=-6.0, confirm_targets=None, on_set=None):
        self.value = initial
        self.confirm_targets = confirm_targets
        self.order: list = []
        self._on_set = on_set

    async def set(self, target):
        self.order.append(("set", round(float(target), 3)))
        if self._on_set is not None:
            self._on_set()
        if self.confirm_targets is None or round(float(target), 3) in {
            round(float(t), 3) for t in self.confirm_targets
        }:
            self.value = float(target)
        else:
            self.value = 999.0  # drifted: readback will not confirm the target
        return True

    async def get(self):
        self.order.append(("get", round(float(self.value), 3)))
        return self.value


@pytest.mark.parametrize(
    ("woofer_peak", "expected_woofer_cap", "expected_tweeter_cap", "anchor"),
    [
        (-20.0, -20.0, -30.8, "declared"),
        (None, 0.0, -10.8, "class_default"),
    ],
    ids=["woofer-declares-a-limit", "woofer-declares-none"],
)
def test_the_hf_ceiling_moves_with_its_ANCHOR_contract_shape(
    caplog, woofer_peak, expected_woofer_cap, expected_tweeter_cap, anchor
):
    """The derived tweeter cap is a delta from the WOOFER's own cap."""
    profile, targets = _profile_and_targets(
        woofer_peak=woofer_peak, tweeter_peak=None, sensitivities={"woofer": 90.0, "tweeter": 100.8},
    )

    def _cap(role):
        return resolve_driver_excitation_ceilings(
            profile,
            targets[role],
        )[1]

    with caplog.at_level(
        "DEBUG", logger="jasper.active_speaker.declaration.excitation_limits"
    ):
        assert _cap("woofer") == pytest.approx(expected_woofer_cap)
        assert _cap("tweeter") == pytest.approx(expected_tweeter_cap)
    fields = event_fields(caplog, "active_speaker.excitation_ceiling_superseded")
    assert fields["anchor"] == anchor
    assert fields["anchor_cap_dbfs"] == f"{expected_woofer_cap:.1f}"
    # -10.8 dB is the sensitivity difference (90.0 - 100.8).
    assert expected_tweeter_cap - expected_woofer_cap == pytest.approx(-10.8)


def test_open_writes_active_intent_before_first_mutation(tmp_path):
    p = tmp_path / "sv.json"
    statuses_seen: list[str] = []

    def _record_status():
        statuses_seen.append(json.loads(p.read_text())["status"])

    vol = FakeVolume(initial=-6.0, on_set=_record_status)
    plan = SessionVolumePlan(state_path=p)

    result = asyncio.run(plan.open(-12.0, owner_door(vol.set, vol.get)))
    assert result is SessionVolumeOpenResult.OPENED
    assert statuses_seen and statuses_seen[0] == "active"
    on_disk = json.loads(p.read_text())
    assert on_disk["status"] == "active"
    assert "opened_at" in on_disk
    assert plan.measurement_volume_db == -12.0
    plan.assert_ready()


@pytest.mark.parametrize("volume_db", [0.1, 6.0, float("nan"), float("inf"), None])
def test_open_refuses_a_positive_or_unreadable_volume_and_moves_nothing(volume_db):
    vol = FakeVolume(initial=-6.0)
    plan = SessionVolumePlan()
    with pytest.raises(SessionVolumePlanError):
        asyncio.run(plan.open(volume_db, owner_door(vol.set, vol.get)))
    assert vol.value == -6.0
    with pytest.raises(SessionVolumePlanError):
        plan.assert_ready()


def test_restore_is_exact_and_once():
    vol = FakeVolume(initial=-6.0)
    plan = SessionVolumePlan()
    assert asyncio.run(plan.open(-12.0, owner_door(vol.set, vol.get))) is SessionVolumeOpenResult.OPENED
    assert vol.value == -12.0
    first = asyncio.run(plan.close(owner_door(vol.set, vol.get)))
    assert first is SessionVolumeRestoreResult.EXACT_RESTORED
    assert vol.value == -6.0
    set_calls = sum(1 for e in vol.order if e[0] == "set")
    again = asyncio.run(plan.close(owner_door(vol.set, vol.get)))
    assert again is SessionVolumeRestoreResult.ALREADY_RESOLVED
    assert sum(1 for e in vol.order if e[0] == "set") == set_calls
    assert plan.unresolved_volume_safety is None


def test_open_confirm_failure_falls_back_to_emergency():
    # Only the emergency floor confirms.
    vol = FakeVolume(initial=-6.0, confirm_targets={-60.0})
    plan = SessionVolumePlan()
    result = asyncio.run(plan.open(-12.0, owner_door(vol.set, vol.get)))
    assert result is SessionVolumeOpenResult.EMERGENCY_ATTENUATED
    assert vol.value == -60.0
    # A confirmed emergency level leaves no open risk.
    assert plan.unresolved_volume_safety is None


def test_open_confirm_failure_no_fallback_latches_unresolved(tmp_path):
    p = tmp_path / "sv.json"
    vol = FakeVolume(initial=-6.0, confirm_targets=set())
    plan = SessionVolumePlan(state_path=p)
    result = asyncio.run(plan.open(-12.0, owner_door(vol.set, vol.get)))
    assert result is SessionVolumeOpenResult.FAILED
    unresolved = plan.unresolved_volume_safety
    assert unresolved is not None
    assert unresolved["emergency_volume_db"] == -60.0
    assert json.loads(p.read_text())["status"] == "unresolved"


def test_wall_clock_ceiling_force_drains_stale_active(tmp_path):
    p = tmp_path / "sv.json"
    vol = FakeVolume(initial=-6.0)
    opener = SessionVolumePlan(state_path=p, wall_clock_ceiling_s=10.0, clock=lambda: 1000.0)
    asyncio.run(opener.open(-12.0, owner_door(vol.set, vol.get)))
    assert vol.value == -12.0

    # A new process, well past the ceiling.
    later = SessionVolumePlan(state_path=p, wall_clock_ceiling_s=10.0, clock=lambda: 5000.0)
    assert later.stale_active() is True
    with pytest.raises(SessionVolumePlanError):
        later.assert_ready()
    drained = asyncio.run(later.enforce_ceiling(owner_door(vol.set, vol.get)))
    assert drained is SessionVolumeRestoreResult.EXACT_RESTORED
    assert vol.value == -6.0
    assert json.loads(p.read_text())["status"] == "resolved"


def test_set_wall_clock_ceiling_stamps_the_next_open_and_stays_bounded(tmp_path):
    """A full crossover-cloud commission legitimately outlasts the default ceiling."""
    p = tmp_path / "sv.json"
    vol = FakeVolume(initial=-6.0)
    plan = SessionVolumePlan(state_path=p, clock=lambda: 1000.0)
    assert plan.wall_clock_ceiling_s == DEFAULT_WALL_CLOCK_CEILING_S

    plan.set_wall_clock_ceiling_s(3360.0)
    asyncio.run(plan.open(-12.0, owner_door(vol.set, vol.get)))
    assert json.loads(p.read_text())["wall_clock_ceiling_s"] == 3360.0
    # Stale under the 1800 s default, but not under its own ceiling.
    fresh = SessionVolumePlan(state_path=p, clock=lambda: 1000.0 + 3000.0)
    assert fresh.stale_active() is False
    late = SessionVolumePlan(state_path=p, clock=lambda: 1000.0 + 3400.0)
    assert late.stale_active() is True

    for bad in (0.0, -1.0, float("nan"), float("inf")):
        with pytest.raises(SessionVolumePlanError):
            plan.set_wall_clock_ceiling_s(bad)
    plan.set_wall_clock_ceiling_s(10 * MAX_WALL_CLOCK_CEILING_S)
    assert plan.wall_clock_ceiling_s == MAX_WALL_CLOCK_CEILING_S


def test_enforce_ceiling_noop_when_fresh(tmp_path):
    p = tmp_path / "sv.json"
    vol = FakeVolume(initial=-6.0)
    opener = SessionVolumePlan(state_path=p, wall_clock_ceiling_s=1800.0, clock=lambda: 1000.0)
    asyncio.run(opener.open(-12.0, owner_door(vol.set, vol.get)))
    fresh = SessionVolumePlan(state_path=p, wall_clock_ceiling_s=1800.0, clock=lambda: 1001.0)
    assert fresh.stale_active() is False
    assert asyncio.run(fresh.enforce_ceiling(owner_door(vol.set, vol.get))) is None
    assert vol.value == -12.0


def test_crash_hydrated_active_is_not_ready_until_recovered(tmp_path):
    p = tmp_path / "sv.json"
    vol = FakeVolume(initial=-6.0)
    opener = SessionVolumePlan(state_path=p, wall_clock_ceiling_s=1800.0, clock=lambda: 1000.0)
    asyncio.run(opener.open(-12.0, owner_door(vol.set, vol.get)))

    # A restart within the ceiling: the status does not become unresolved.
    reborn = SessionVolumePlan(state_path=p, wall_clock_ceiling_s=1800.0, clock=lambda: 1005.0)
    assert reborn.unresolved_volume_safety is None
    assert reborn.stale_active() is False
    # This process does not own the volume, so the plan is not usable.
    with pytest.raises(SessionVolumePlanError):
        reborn.assert_ready()
    recovered = asyncio.run(reborn.recover_unresolved(owner_door(vol.set, vol.get)))
    assert recovered is SessionVolumeRestoreResult.EXACT_RESTORED
    assert vol.value == -6.0


def test_needs_recovery_true_for_unresolved_and_foreign_active(tmp_path):
    p1 = tmp_path / "sv1.json"
    vol = FakeVolume(initial=-6.0, confirm_targets=set())
    plan1 = SessionVolumePlan(state_path=p1)
    asyncio.run(plan1.open(-12.0, owner_door(vol.set, vol.get)))
    assert plan1.unresolved_volume_safety is not None
    assert plan1.needs_recovery is True

    # Crash-hydrated active within the ceiling: needs_recovery is the ONLY signal.
    p2 = tmp_path / "sv2.json"
    vol2 = FakeVolume(initial=-6.0)
    opener = SessionVolumePlan(
        state_path=p2, wall_clock_ceiling_s=1800.0, clock=lambda: 1000.0
    )
    asyncio.run(opener.open(-12.0, owner_door(vol2.set, vol2.get)))
    assert opener.needs_recovery is False  # owned by this process
    reborn = SessionVolumePlan(
        state_path=p2, wall_clock_ceiling_s=1800.0, clock=lambda: 1005.0
    )
    assert reborn.unresolved_volume_safety is None
    assert reborn.needs_recovery is True

    asyncio.run(reborn.recover_unresolved(owner_door(vol2.set, vol2.get)))
    assert reborn.needs_recovery is False

    assert SessionVolumePlan().needs_recovery is False


def test_hydrated_malformed_state_is_unresolved(tmp_path):
    p = tmp_path / "sv.json"
    p.write_text("{ not valid json")
    plan = SessionVolumePlan(state_path=p)
    assert plan.unresolved_volume_safety is not None
    with pytest.raises(SessionVolumePlanError):
        plan.assert_ready()


def test_open_refuses_over_unresolved_state(tmp_path):
    p = tmp_path / "sv.json"
    p.write_text("garbage")
    vol = FakeVolume()
    plan = SessionVolumePlan(state_path=p)
    with pytest.raises(SessionVolumePlanError, match="recover it"):
        asyncio.run(plan.open(-12.0, owner_door(vol.set, vol.get)))


#: EVERY ``VolumeDoor`` that this repo ships. A door must answer for the FADER, not
#: for an owner's intent: ``VolumeOwner.declare_household_level_db`` returns ``True``
#: for a deferral that wrote nothing, and a door that passes that on lets
#: ``plan.close`` clear the intent with the speaker still at measurement level.
DOOR_FACTORIES = [pytest.param(lambda vol: owner_door(vol.set, vol.get), id="owner")]


@pytest.mark.parametrize("door_factory", DOOR_FACTORIES)
def test_establish_is_true_only_when_the_fader_confirms(door_factory):
    confirms = FakeVolume(initial=-6.0)
    drifts = FakeVolume(initial=-6.0, confirm_targets=set())
    establish = "establish_measurement_level_db"
    assert asyncio.run(getattr(door_factory(confirms), establish)(-12.0)) is True
    assert asyncio.run(getattr(door_factory(drifts), establish)(-12.0)) is False


@pytest.mark.parametrize("door_factory", DOOR_FACTORIES)
def test_restore_lands_or_fails_but_never_reports_an_unwritten_level(
    door_factory,
):
    confirms = FakeVolume(initial=-6.0)
    drifts = FakeVolume(initial=-6.0, confirm_targets=set())
    restore = "restore_household_level_db"
    assert asyncio.run(
        getattr(door_factory(confirms), restore)(-12.0)
    ) is RestoreOutcome.LANDED
    assert asyncio.run(
        getattr(door_factory(drifts), restore)(-12.0)
    ) is RestoreOutcome.FAILED


@pytest.mark.parametrize("door_factory", DOOR_FACTORIES)
def test_the_door_reads_the_household_level_the_fader_actually_carries(
    door_factory,
):
    vol = FakeVolume(initial=-6.0)
    assert asyncio.run(door_factory(vol).read_household_level_db()) == -6.0


@pytest.mark.parametrize("door_factory", DOOR_FACTORIES)
def test_a_door_that_cannot_confirm_either_candidate_latches_unresolved(
    tmp_path, door_factory,
):
    """The order: exact, then emergency, then the latch."""
    opener = FakeVolume(initial=-6.0, confirm_targets={-12.0})
    plan = SessionVolumePlan(state_path=tmp_path / "sv.json")
    assert asyncio.run(
        plan.open(-12.0, door_factory(opener))
    ) is SessionVolumeOpenResult.OPENED
    stuck = FakeVolume(initial=-12.0, confirm_targets=set())
    assert asyncio.run(
        plan.close(door_factory(stuck))
    ) is SessionVolumeRestoreResult.FAILED
    assert [t for verb, t in stuck.order if verb == "set"] == [-6.0, -60.0]
    assert plan.unresolved_volume_safety is not None
