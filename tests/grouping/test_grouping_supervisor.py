# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import json
import logging
from types import SimpleNamespace

import pytest

from jasper.platform.control_client import (
    PEER_DETAIL_MAX_CHARS,
    ControlError,
    ControlResponse,
)
from jasper.control.grouping_supervisor import (
    GroupingSupervisor,
)
from jasper.control.grouping_supervisor import logger as _gs_logger
from jasper.grouping.config import GroupingConfig
from jasper.multiroom import household_credential, peers
from tests._log_events import event_fields


def _cfg(
    *,
    enabled: bool = True,
    role: str = "follower",
    channel: str = "left",
    error: str | None = None,
    peer_addr: str = "",
    peer_name: str = "",
) -> GroupingConfig:
    return GroupingConfig(
        enabled=enabled,
        role=role,
        channel=channel,
        bond_id="bond-1" if enabled else "",
        leader_addr="jts.local" if role == "follower" else "",
        buffer_ms=400,
        codec="flac",
        error=error,
        peer_addr=peer_addr,
        peer_name=peer_name,
    )


SERVING = {"dac_content": {"enabled": True, "serving_fifo": True}}
STARVED = {"dac_content": {"enabled": True, "serving_fifo": False}}
NOT_ARMED = {"dac_content": {"enabled": False}}


class _FakeSupervisor(GroupingSupervisor):
    def __init__(self, **kw) -> None:
        super().__init__(
            interval_sec=0.0,
            jitter_sec=0.0,
            cold_start_sec=0.0,
            **kw,
        )
        self.cfg: GroupingConfig = _cfg()
        self.status_results: list = []
        self.binding_results: list = []
        self.binding_calls = 0
        self.kick_calls = 0
        self.kick_error: BaseException | None = None
        self.now: float = 0.0
        self.topology_state = (False, True)

    def load_grouping(self) -> GroupingConfig:
        return self.cfg

    def output_topology_state(self) -> tuple[bool | None, bool]:
        return self.topology_state

    async def outputd_status(self) -> dict | None:
        result = self.status_results.pop(0)
        if isinstance(result, BaseException):
            raise result
        return result

    async def repair_bindings(self) -> dict:
        self.binding_calls += 1
        if not self.binding_results:
            return {"reachable": True, "groups": 1, "fixed": 0, "failed": 0}
        result = self.binding_results.pop(0)
        if isinstance(result, BaseException):
            raise result
        return result

    async def kick_reconciler(self) -> None:
        self.kick_calls += 1
        if self.kick_error is not None:
            raise self.kick_error

    def _now(self) -> float:
        return self.now


# ---------- watch gating ----------


async def test_solo_config_skips_all_probes():
    sup = _FakeSupervisor()
    sup.cfg = _cfg(enabled=False)
    # No status_results scripted — a probe would pop from an empty
    # list and raise, so completing cleanly proves nothing probed.
    await sup._tick()
    assert sup.watching is False
    assert sup.binding_calls == 0
    assert sup.consecutive_starved == 0
    assert sup.last_poll_starved is None


async def test_bonded_but_invalid_config_skips_all_probes():
    sup = _FakeSupervisor()
    sup.cfg = _cfg(error="JASPER_GROUPING_BOND_ID is empty (grouping is on)")
    await sup._tick()
    assert sup.watching is False
    assert sup.binding_calls == 0


async def test_returning_to_solo_resets_starved_counter():
    sup = _FakeSupervisor(starved_threshold=3)
    sup.status_results = [STARVED, STARVED]
    await sup._tick()
    await sup._tick()
    assert sup.consecutive_starved == 2
    sup.cfg = _cfg(enabled=False)
    await sup._tick()
    assert sup.consecutive_starved == 0
    assert sup.watching is False


# ---------- starvation policy ----------


async def test_healthy_member_keeps_counter_zero():
    sup = _FakeSupervisor()
    sup.status_results = [SERVING, SERVING, SERVING]
    for _ in range(3):
        await sup._tick()
    assert sup.watching is True
    assert sup.consecutive_starved == 0
    assert sup.kick_calls == 0
    assert sup.last_poll_starved is False


async def test_threshold_triggers_exactly_one_kick():
    sup = _FakeSupervisor(starved_threshold=3)
    sup.status_results = [STARVED] * 3
    for _ in range(3):
        await sup._tick()
    assert sup.kick_calls == 1
    assert sup.kick_count == 1
    assert sup.consecutive_starved == 0  # reset after action


async def test_below_threshold_does_not_kick():
    sup = _FakeSupervisor(starved_threshold=3)
    sup.status_results = [STARVED, STARVED]
    for _ in range(2):
        await sup._tick()
    assert sup.kick_calls == 0
    assert sup.consecutive_starved == 2


async def test_unreachable_outputd_counts_as_starved():
    sup = _FakeSupervisor(starved_threshold=3)
    sup.status_results = [None] * 3
    for _ in range(3):
        await sup._tick()
    assert sup.kick_calls == 1


async def test_lane_not_armed_counts_as_starved():
    sup = _FakeSupervisor(starved_threshold=3)
    sup.status_results = [NOT_ARMED] * 3
    for _ in range(3):
        await sup._tick()
    assert sup.kick_calls == 1


async def test_status_exception_counts_as_starved():
    sup = _FakeSupervisor(starved_threshold=3)
    sup.status_results = [RuntimeError("boom")] * 3
    for _ in range(3):
        await sup._tick()
    assert sup.kick_calls == 1


@pytest.mark.parametrize("role", ["leader", "follower"])
@pytest.mark.parametrize("topology_state", [(True, False), (False, False), (None, False)])
async def test_unarmed_topology_does_not_watch_dac_content(role, topology_state):
    sup = _FakeSupervisor(starved_threshold=3)
    sup.cfg = _cfg(role=role)
    sup.topology_state = topology_state
    for _ in range(5):
        await sup._tick()
    assert sup.kick_calls == 0
    assert sup.snapshot()["consecutive_starved"] == 0
    assert sup.snapshot()["last_poll_starved"] is None
    assert sup.snapshot()["watching"] is True
    if role == "leader":
        assert sup.binding_calls >= 1


async def test_passive_leader_still_kicks_on_starved_dac_content():
    # A PASSIVE (dumb) leader DOES use the dac_content round-trip, so a
    # genuinely starved lane must still kick. Proves the skip is
    # active-endpoint-only, not role-blind ("don't self-kick on leaders").
    sup = _FakeSupervisor(starved_threshold=3)
    sup.cfg = _cfg(role="leader", channel="left")
    sup.topology_state = (False, True)
    sup.status_results = [NOT_ARMED] * 3
    for _ in range(3):
        await sup._tick()
    assert sup.kick_calls == 1


async def test_recovery_resets_counter_between_starved_polls():
    sup = _FakeSupervisor(starved_threshold=3)
    sup.status_results = [STARVED, STARVED, SERVING, STARVED, STARVED]
    for _ in range(5):
        await sup._tick()
    assert sup.consecutive_starved == 2
    assert sup.kick_calls == 0


async def test_rate_limit_blocks_second_kick_in_window():
    sup = _FakeSupervisor(starved_threshold=3, kick_rate_limit_sec=600.0)
    sup.status_results = [STARVED] * 6
    sup.now = 0.0
    for _ in range(3):
        await sup._tick()
    assert sup.kick_calls == 1
    sup.now = 300.0  # half-way through the window
    for _ in range(3):
        await sup._tick()
    assert sup.kick_calls == 1  # still blocked
    assert sup.rate_limited_count == 1


async def test_rate_limit_allows_second_kick_after_window():
    sup = _FakeSupervisor(starved_threshold=3, kick_rate_limit_sec=600.0)
    sup.status_results = [STARVED] * 6
    sup.now = 0.0
    for _ in range(3):
        await sup._tick()
    assert sup.kick_calls == 1
    sup.now = 700.0  # past window
    for _ in range(3):
        await sup._tick()
    assert sup.kick_calls == 2


async def test_kick_failure_is_swallowed():
    sup = _FakeSupervisor(starved_threshold=3)
    sup.status_results = [STARVED] * 3
    sup.kick_error = RuntimeError("systemctl boom")
    for _ in range(3):
        await sup._tick()  # must not raise
    assert sup.kick_calls == 1
    assert sup.kick_count == 1  # the attempt is still counted/visible


# ---------- binding read-repair ----------


async def test_follower_never_runs_binding_repair():
    sup = _FakeSupervisor()
    sup.cfg = _cfg(role="follower")
    sup.status_results = [SERVING]
    await sup._tick()
    assert sup.binding_calls == 0


async def test_leader_runs_binding_repair_each_tick():
    sup = _FakeSupervisor()
    sup.cfg = _cfg(role="leader")
    sup.status_results = [SERVING, SERVING]
    for _ in range(2):
        await sup._tick()
    assert sup.binding_calls == 2
    assert sup.binding_last_reachable is True


async def test_binding_repair_totals_accumulate():
    sup = _FakeSupervisor()
    sup.cfg = _cfg(role="leader")
    sup.status_results = [SERVING, SERVING]
    sup.binding_results = [
        {"reachable": True, "groups": 2, "fixed": 1, "failed": 0},
        {"reachable": False, "groups": 0, "fixed": 0, "failed": 0},
    ]
    await sup._tick()
    assert sup.binding_fixed_total == 1
    assert sup.binding_last_repair_at is not None
    await sup._tick()
    assert sup.binding_last_reachable is False
    assert sup.binding_fixed_total == 1


async def test_binding_crash_does_not_block_starvation_watch():
    sup = _FakeSupervisor(starved_threshold=3)
    sup.cfg = _cfg(role="leader")
    sup.status_results = [STARVED] * 3
    sup.binding_results = [RuntimeError("rpc boom")] * 3
    for _ in range(3):
        await sup._tick()  # must not raise
    assert sup.kick_calls == 1


# ---------- autonomous reassertion ----------


PEER = "192.168.1.9"
PAIRED = {"role": "leader", "channel": "left", "peer_addr": PEER, "peer_name": "Right"}
FOLLOWER_BODY = {
    "enabled": True,
    "role": "follower",
    "channel": "right",
    "bond_id": "bond-1",
    "leader_addr": "jts.local",
    "peer_addr": "",
    "peer_name": "",
}


@pytest.fixture
def peer_http(monkeypatch, tmp_path):
    """Answer the recorded peer's two endpoints: ``get`` and ``post`` hold the
    response to return or the exception to raise; ``posts`` records the sent
    requests and ``name`` is what the address advertises now ("": nothing). The
    last speaker list still names the peer. The peer starts solo and the household
    secret file absent."""
    fake = SimpleNamespace(
        get=ControlResponse(200, json.dumps({"grouping": {"enabled": False}}).encode()),
        post=ControlResponse(200, b""), posts=[], name="Right",
    )

    def answer(result):
        if isinstance(result, Exception):
            raise result
        return result

    def fake_post(path, body, *, base_url, headers, **_kw):
        fake.posts.append((base_url, path, body, headers))
        return answer(fake.post)

    monkeypatch.setattr(peers, "control_get", lambda path, **_kw: answer(fake.get))
    monkeypatch.setattr(peers, "control_post", fake_post)
    monkeypatch.setattr(peers, "self_addresses", lambda: set())
    monkeypatch.setattr(peers, "leader_handle", lambda: "jts.local")
    monkeypatch.setitem(peers._disc_cache, "result", [{"address": PEER, "name": "Right"}])
    monkeypatch.setattr(
        peers, "_discover_speakers",
        lambda: [{"address": PEER, "name": fake.name}] if fake.name else [],
    )
    monkeypatch.setattr(
        household_credential, "SECRET_FILE", str(tmp_path / "household_secret"),
    )
    return fake


async def test_leader_reasserts_its_recorded_follower_with_household_secret(peer_http):
    """A leader repairing its recorded peer presents X-JTS-Household."""
    household_credential.adopt("hh-secret")
    sup = _FakeSupervisor()
    sup.cfg = _cfg(**PAIRED)
    sup.status_results = [SERVING]

    await sup._tick()

    assert peer_http.posts == [(
        f"http://{PEER}:8780",
        "/grouping/set",
        FOLLOWER_BODY,
        {"X-JTS-Household": "hh-secret"},
    )]
    assert sup.reassert_attempt_count == 1
    assert sup.reassert_last_ok is True


@pytest.mark.parametrize(("recorded", "answer"), [
    pytest.param("Right", {"name": "Kitchen"}, id="another-speaker-has-the-address"),
    pytest.param("Right", {"name": ""}, id="only-an-old-list-names-the-address"),
    pytest.param("", {"name": ""}, id="no-name-was-recorded"),
    pytest.param("Right", {"get": ControlResponse(404, b"")}, id="not-a-speaker"),
])
async def test_the_household_secret_goes_only_to_the_recorded_peer(
    peer_http, recorded, answer,
):
    """A speaker that was never paired accepts the POST and joins the pair."""
    vars(peer_http).update(answer)
    sup = _FakeSupervisor()
    sup.cfg = _cfg(**{**PAIRED, "peer_name": recorded})
    sup.status_results = [SERVING]

    await sup._tick()

    assert peer_http.posts == []
    assert (sup.reassert_failed_count, sup.reassert_last_ok) == (1, False)


async def test_leader_reassert_skips_already_converged_follower(peer_http):
    peer_http.get = ControlResponse(
        200, json.dumps({"grouping": FOLLOWER_BODY}).encode(),
    )
    sup = _FakeSupervisor()
    sup.cfg = _cfg(**PAIRED)
    sup.status_results = [SERVING]

    await sup._tick()

    assert peer_http.posts == []
    assert sup.reassert_attempt_count == 0
    assert sup.reassert_last_ok is True


async def test_leader_reassert_skips_a_non_pair_shape(peer_http):
    sup = _FakeSupervisor()
    sup.cfg = _cfg(**{**PAIRED, "channel": "mono"})
    sup.status_results = [SERVING]

    await sup._tick()

    assert peer_http.posts == []


async def test_unreachable_peer_does_not_block_starvation_watch(peer_http):
    peer_http.get = peer_http.post = ControlError("connection refused")
    sup = _FakeSupervisor(starved_threshold=1)
    sup.cfg = _cfg(**PAIRED)
    sup.status_results = [STARVED]

    await sup._tick()

    assert sup.kick_calls == 1
    assert sup.reassert_attempt_count == sup.reassert_failed_count == 1
    assert sup.reassert_last_ok is False


# ---------- snapshot ----------


async def test_snapshot_keys_and_values():
    sup = _FakeSupervisor()
    sup.cfg = _cfg(role="leader")
    sup.status_results = [SERVING]
    await sup._tick()
    snap = sup.snapshot()
    assert set(snap.keys()) == {
        "enabled", "watching", "last_poll_at", "last_poll_starved",
        "consecutive_starved", "kick_count", "last_kick_at",
        "rate_limited_count", "binding", "reassert",
    }
    assert snap["enabled"] is True
    assert snap["watching"] is True
    assert snap["last_poll_starved"] is False
    assert set(snap["binding"].keys()) == {
        "last_reachable", "fixed_total", "failed_total", "last_repair_at",
    }
    assert set(snap["reassert"].keys()) == {
        "attempt_total", "failed_total", "last_attempt_at", "last_ok",
        "last_detail",
    }


async def test_reassert_redacts_secret_shaped_body_before_capping(
    peer_http, caplog,
):
    """A peer's /grouping/set error body can echo the household credential
    in a shape none of `redact_secrets`' keyword patterns recognise (a bare
    JSON field, no `token=`/`X-JTS-Household:` neighbour) — only a literal
    pass catches it, and it must run before the cap to 160 chars: the
    credential here straddles the cap boundary, so cap-then-redact would leave
    its leading bytes exposed where redact-then-cap leaves none."""
    household = "kR3n9QpZ7sT2vX8b"
    household_credential.adopt(household)

    # A straddling credential is what distinguishes redact-then-cap from
    # cap-then-redact; one wholly inside the cap window would pass either way.
    prefix = '{"error":"household_mismatch","presented":"'
    pad = "f" * (PEER_DETAIL_MAX_CHARS - len(prefix) - len("<redacted>"))
    body = (prefix + pad + household + '"}').encode()

    peer_http.post = ControlResponse(400, body)
    sup = GroupingSupervisor()
    cfg = _cfg(**PAIRED)

    with caplog.at_level(logging.WARNING, logger=_gs_logger.name):
        await sup._reassert_peer_tick(cfg)

    assert sup.reassert_last_ok is False
    assert household[:8] not in sup.reassert_last_detail
    assert len(sup.reassert_last_detail) == len("HTTP 400: ") + PEER_DETAIL_MAX_CHARS

    fields = event_fields(caplog, "grouping_supervisor.reassert_failed")
    assert household[:8] not in fields["detail"]
    assert fields["detail"] == sup.reassert_last_detail


async def test_unbond_resets_the_journal_noise_latches():
    """The once-per-streak WARN latch ends with the streak: going solo
    clears it, so a later re-bond's first starvation logs its full WARN
    buildup again instead of arriving pre-silenced at DEBUG."""
    sup = _FakeSupervisor(starved_threshold=2)
    sup.status_results = [STARVED, STARVED]
    for _ in range(2):
        await sup._tick()
    assert sup._streak_warned is True  # latched after the threshold kick
    sup.cfg = _cfg(enabled=False)
    await sup._tick()
    assert sup._streak_warned is False
    assert sup._rate_limit_warned_window is None
