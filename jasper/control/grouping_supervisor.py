# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Runtime liveness supervisor for a bonded multiroom member.

It catches two silences that leave every unit green: a sustained outputd
silence fallback on the dac-content ring (repair: a rate-limited reconciler
kick) and, on a leader, a snapcast group rebound to another stream (repair:
re-pin on every poll). No session gate: a starved lane plays no music. It
never unwinds a bond to solo. See issue #4860.
"""
from __future__ import annotations

import asyncio
import logging
import threading
import time
from collections.abc import Mapping
from concurrent.futures import Future
from typing import TYPE_CHECKING, Any, cast

from jasper.identity import reader as identity
from jasper.platform.log_event import log_event
from jasper.platform.status_socket import OUTPUTD_STATUS_SOCKET

from ..multiroom import household_credential
from ..platform.control_client import (
    CONTROL_PORT,
    PEER_RESPONSE_MAX_BYTES,
    AsyncControlClient,
    peer_detail,
)
from ..platform.uds import local_status_json
from .supervisor_runtime import (
    run_supervisor_loop,
    snapshot_or_disabled,
    spawn_on_control_loop,
)
from ..grouping.config import (
    SNAP_STREAM_ID,
    GroupingConfig,
    is_active_member,
    load_config,
)
from ..multiroom.grouping_env import output_topology_state
from ..multiroom.state import parse_grouping_response
from ..multiroom.snapcast_rpc import ensure_groups_on_stream

if TYPE_CHECKING:
    from jasper.platform.status_types import OutputdStatus

logger = logging.getLogger(__name__)

RECONCILE_KICK_HELPER = "/usr/local/sbin/jasper-grouping-reconcile-kick"


def _paired_follower_channel(leader_channel: str) -> str | None:
    """A pair is two speakers, left and right."""
    return {"left": "right", "right": "left"}.get(leader_channel)


class GroupingSupervisor:
    """Polls bond runtime truth; kicks the reconciler on confident starvation."""

    DEFAULT_INTERVAL_SEC = 30.0
    DEFAULT_JITTER_SEC = 3.0
    DEFAULT_PROBE_TIMEOUT_SEC = 2.0
    # 3 polls ≈ 90 s: long enough to absorb a deploy's outputd restart or a
    # reconcile mid-run, short enough that a dead dataplane heals in two minutes.
    DEFAULT_STARVED_THRESHOLD = 3
    DEFAULT_KICK_RATE_LIMIT_SEC = 600.0
    DEFAULT_COLD_START_SEC = 60.0

    def __init__(
        self,
        *,
        interval_sec: float = DEFAULT_INTERVAL_SEC,
        jitter_sec: float = DEFAULT_JITTER_SEC,
        probe_timeout_sec: float = DEFAULT_PROBE_TIMEOUT_SEC,
        starved_threshold: int = DEFAULT_STARVED_THRESHOLD,
        kick_rate_limit_sec: float = DEFAULT_KICK_RATE_LIMIT_SEC,
        cold_start_sec: float = DEFAULT_COLD_START_SEC,
    ) -> None:
        self._interval = interval_sec
        self._jitter = jitter_sec
        self._probe_timeout = probe_timeout_sec
        self._threshold = starved_threshold
        self._rate_limit = kick_rate_limit_sec
        self._cold_start = cold_start_sec
        # Read by snapshot() for /state; *_at fields are wall-clock.
        self.watching: bool = False          # bonded-active at last poll
        self.last_poll_at: float | None = None
        self.last_poll_starved: bool | None = None
        self.consecutive_starved: int = 0
        self.kick_count: int = 0
        self.last_kick_at: float | None = None
        self.rate_limited_count: int = 0
        self.binding_last_reachable: bool | None = None
        self.binding_fixed_total: int = 0
        self.binding_failed_total: int = 0
        self.binding_last_repair_at: float | None = None
        self.reassert_attempt_count: int = 0
        self.reassert_failed_count: int = 0
        self.reassert_last_attempt_at: float | None = None
        self.reassert_last_ok: bool | None = None
        self.reassert_last_detail: str = ""
        # Monotonic, so an NTP jump cannot reopen or extend the window.
        self._last_kick_monotonic: float | None = None
        # Journal-noise latches: a follower whose leader is unplugged for weeks is
        # a legitimate state. WARN once per starvation streak and once per kick
        # window, ERROR once per kick, DEBUG otherwise.
        self._streak_warned: bool = False
        self._rate_limit_warned_window: float | None = None
        self._reassert_failed_latched: bool = False

    # ---- main loop ----

    async def run(self) -> None:
        await run_supervisor_loop(
            tick=self._tick,
            cold_start_sec=self._cold_start,
            interval_sec=self._interval,
            jitter_sec=self._jitter,
            logger=logger,
            start_event="grouping_supervisor.start",
            tick_crash_event="grouping_supervisor.tick_crash",
            start_fields={
                "interval": f"{self._interval:.0f}s",
                "threshold": self._threshold,
                "rate_limit": f"{self._rate_limit:.0f}s",
            },
        )

    async def _tick(self) -> None:
        cfg = self.load_grouping()
        self.last_poll_at = time.time()
        if not is_active_member(cfg):
            # Solo, or bonded-but-invalid: the reconciler refuses to run a broken
            # bond, so there is no dataplane to supervise.
            self.watching = False
            self.last_poll_starved = None
            self.consecutive_starved = 0
            self._streak_warned = False
            self._rate_limit_warned_window = None
            return
        self.watching = True
        if cfg.role == "leader":
            await self._binding_tick()
        await self._starvation_tick()
        if cfg.role == "leader":
            await self._reassert_peer_tick(cfg)

    async def _binding_tick(self) -> None:
        """Read-repair of snapcast group→stream bindings, on every poll."""
        try:
            report = await self.repair_bindings()
        except Exception:  # noqa: BLE001
            log_event(
                logger,
                "grouping_supervisor.binding_crash",
                level=logging.ERROR,
                exc_info=True,
            )
            return
        self.binding_last_reachable = bool(report.get("reachable"))
        fixed = int(report.get("fixed", 0))
        failed = int(report.get("failed", 0))
        self.binding_fixed_total += fixed
        self.binding_failed_total += failed
        if fixed or failed:
            self.binding_last_repair_at = time.time()
            # Runtime drift is rare: something rebound a group since the last
            # reconcile.
            log_event(
                logger,
                "grouping_supervisor.binding_repaired",
                fixed=fixed,
                failed=failed,
                stream=SNAP_STREAM_ID,
                level=logging.WARNING,
            )

    async def _reassert_peer_tick(self, cfg: GroupingConfig) -> None:
        """Leader-only re-grouping of the persisted pair sibling.

        Uses the roster the /rooms wizard recorded on the leader, not broad
        discovery, so a repair loop cannot reconfigure a foreign same-bond
        claimer. A matching follower is left untouched: an idempotent
        /grouping/set every 30 s would kick its reconciler.
        """
        desired = self.peer_reassert_body(cfg)
        if desired is None:
            return
        try:
            current = await self.read_peer_grouping(cfg.peer_addr)
        except Exception:  # noqa: BLE001
            current = None
            log_event(
                logger,
                "grouping_supervisor.reassert_read_crash",
                peer=cfg.peer_addr,
                level=logging.ERROR,
                exc_info=True,
            )
        if self.peer_grouping_matches(current, desired):
            self.reassert_last_ok = True
            self.reassert_last_detail = "already-converged"
            self._reassert_failed_latched = False
            return

        self.reassert_attempt_count += 1
        self.reassert_last_attempt_at = time.time()
        try:
            ok, detail = await self.post_peer_grouping(cfg.peer_addr, desired)
        except Exception as exc:  # noqa: BLE001
            ok, detail = False, peer_detail(
                repr(exc), household_credential.current() or "",
            )
            log_event(
                logger,
                "grouping_supervisor.reassert_post_crash",
                peer=cfg.peer_addr,
                level=logging.ERROR,
                exc_info=True,
            )
        self.reassert_last_ok = ok
        # Already bounded: `peer_detail` output (redacted, then capped) or a bare
        # `HTTP <status>`. A second cap would crop the `<redacted>` marker.
        self.reassert_last_detail = detail
        if ok:
            self._reassert_failed_latched = False
            log_event(
                logger,
                "grouping_supervisor.reasserted",
                peer=cfg.peer_addr,
                bond=cfg.bond_id,
            )
            return
        self.reassert_failed_count += 1
        level = logging.DEBUG if self._reassert_failed_latched else logging.WARNING
        self._reassert_failed_latched = True
        log_event(
            logger,
            "grouping_supervisor.reassert_failed",
            peer=cfg.peer_addr,
            bond=cfg.bond_id,
            detail=self.reassert_last_detail,
            level=level,
        )

    async def _starvation_tick(self) -> None:
        active_endpoint, flat_output_allowed = self.output_topology_state()
        if active_endpoint is not False or not flat_output_allowed:
            self.last_poll_starved = None
            self.consecutive_starved = 0
            self._streak_warned = False
            self._rate_limit_warned_window = None
            return
        status = None
        try:
            status = await self.outputd_status()
        except Exception:  # noqa: BLE001
            log_event(
                logger,
                "grouping_supervisor.status_crash",
                level=logging.ERROR,
                exc_info=True,
            )
        dac: Mapping[str, Any] = (status.get("dac_content") if status else None) or {}
        # "outputd unreachable" and "lane never armed" count as starved on
        # purpose: the reconciler kick converges both, and the threshold absorbs
        # a deploy restart or a reconcile mid-run.
        starved = not (
            dac.get("enabled") is True and dac.get("serving_fifo") is True
        )
        self.last_poll_starved = starved
        if not starved:
            self.consecutive_starved = 0
            self._streak_warned = False
            self._rate_limit_warned_window = None
            return
        self.consecutive_starved += 1
        level = logging.DEBUG if self._streak_warned else logging.WARNING
        log_event(
            logger,
            "grouping_supervisor.starved",
            consecutive=self.consecutive_starved,
            threshold=self._threshold,
            outputd_reachable=status is not None,
            lane_enabled=dac.get("enabled") is True,
            level=level,
        )
        if self.consecutive_starved >= self._threshold:
            self._streak_warned = True
        if self.consecutive_starved < self._threshold:
            return
        mono = self._now()
        if (
            self._last_kick_monotonic is not None
            and mono - self._last_kick_monotonic < self._rate_limit
        ):
            self.rate_limited_count += 1
            level = (
                logging.DEBUG
                if self._rate_limit_warned_window == self._last_kick_monotonic
                else logging.WARNING
            )
            self._rate_limit_warned_window = self._last_kick_monotonic
            log_event(
                logger,
                "grouping_supervisor.kick_rate_limited",
                since_last_kick=f"{mono - self._last_kick_monotonic:.0f}s",
                limit=f"{self._rate_limit:.0f}s",
                level=level,
            )
            return
        self._last_kick_monotonic = mono
        self.last_kick_at = time.time()
        self.kick_count += 1
        # Give the reconciler a full threshold's worth of polls to take effect.
        self.consecutive_starved = 0
        log_event(
            logger,
            "grouping_supervisor.starved_detected",
            action="kick_reconcile",
            count=self.kick_count,
            level=logging.ERROR,
        )
        try:
            await self.kick_reconciler()
        except Exception:  # noqa: BLE001
            log_event(
                logger,
                "grouping_supervisor.kick_failed",
                level=logging.ERROR,
                exc_info=True,
            )

    # ---- overridable IO ----

    def load_grouping(self) -> GroupingConfig:
        return load_config()

    def output_topology_state(self) -> tuple[bool | None, bool]:
        return output_topology_state()

    async def outputd_status(self) -> OutputdStatus | None:
        return cast("OutputdStatus | None", await local_status_json(
            OUTPUTD_STATUS_SOCKET, timeout=self._probe_timeout,
        ))

    async def repair_bindings(self) -> dict[str, Any]:
        """Run the binding pin once; the next poll is the retry.
        ensure_groups_on_stream is sync urllib, so it runs off the event loop."""
        return await asyncio.to_thread(
            ensure_groups_on_stream, SNAP_STREAM_ID, attempts=1,
        )

    def peer_reassert_body(self, cfg: GroupingConfig) -> dict[str, Any] | None:
        """Desired follower /grouping/set payload, or None when this speaker is
        not the leader of a left/right pair."""
        if cfg.role != "leader" or not cfg.peer_addr or not cfg.bond_id:
            return None
        follower_channel = _paired_follower_channel(cfg.channel)
        if follower_channel is None:
            return None
        return {
            "enabled": True,
            "role": "follower",
            "channel": follower_channel,
            "bond_id": cfg.bond_id,
            "leader_addr": self.leader_handle(),
            # A follower must not retain a roster from a previous leadership role.
            "peer_addr": "",
            "peer_name": "",
        }

    def peer_grouping_matches(
        self, current: dict[str, Any] | None, desired: dict[str, Any],
    ) -> bool:
        if not isinstance(current, dict):
            return False
        for key in (
            "enabled", "role", "channel", "bond_id", "leader_addr",
            "peer_addr", "peer_name",
        ):
            if current.get(key) != desired.get(key):
                return False
        return True

    async def read_peer_grouping(self, peer_addr: str) -> dict[str, Any] | None:
        """Read the roster peer's grouping state; None on any bad response."""
        try:
            resp = await self.peer_client(peer_addr).get("/grouping")
            if not resp.ok:
                return None
            parsed = resp.json()
        except Exception:  # noqa: BLE001
            return None
        if not isinstance(parsed, dict):
            return None
        return parse_grouping_response(parsed)

    async def post_peer_grouping(
        self, peer_addr: str, body: dict[str, Any],
    ) -> tuple[bool, str]:
        headers = self.household_headers()
        credential = (headers or {}).get("X-JTS-Household", "")
        try:
            resp = await self.peer_client(peer_addr).post(
                "/grouping/set",
                body,
                headers=headers,
            )
        except Exception as exc:  # noqa: BLE001 — peer offline is expected IO
            return False, peer_detail(repr(exc), credential)
        detail = f"HTTP {resp.status}"
        if not resp.ok and resp.body:
            detail = f"{detail}: {peer_detail(resp.body, credential)}"
        return resp.ok, detail

    def peer_client(self, peer_addr: str) -> AsyncControlClient:
        return AsyncControlClient(
            f"http://{peer_addr}:{CONTROL_PORT}",
            max_bytes=PEER_RESPONSE_MAX_BYTES,
        )

    def household_headers(self) -> dict[str, str] | None:
        secret = household_credential.current()
        if not secret:
            return None
        return {"X-JTS-Household": secret}

    def leader_handle(self) -> str:
        return identity.read_identity().hostname

    async def kick_reconciler(self) -> None:
        """Launch the shared kick helper without blocking polls. It joins any
        in-flight pass and queues one fresh pass; it never restarts a oneshot
        mid-transition."""
        await asyncio.create_subprocess_exec(
            RECONCILE_KICK_HELPER,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )

    # ---- accessors ----

    def _now(self) -> float:
        return time.monotonic()

    def snapshot(self) -> dict[str, Any]:
        return {
            "enabled": True,
            "watching": self.watching,
            "last_poll_at": self.last_poll_at,
            "last_poll_starved": self.last_poll_starved,
            "consecutive_starved": self.consecutive_starved,
            "kick_count": self.kick_count,
            "last_kick_at": self.last_kick_at,
            "rate_limited_count": self.rate_limited_count,
            "binding": {
                "last_reachable": self.binding_last_reachable,
                "fixed_total": self.binding_fixed_total,
                "failed_total": self.binding_failed_total,
                "last_repair_at": self.binding_last_repair_at,
            },
            "reassert": {
                "attempt_total": self.reassert_attempt_count,
                "failed_total": self.reassert_failed_count,
                "last_attempt_at": self.reassert_last_attempt_at,
                "last_ok": self.reassert_last_ok,
                "last_detail": self.reassert_last_detail,
            },
        }


# Both None unless this speaker is an active bond member. HTTP handler threads
# call sync_supervisor().
_supervisor: GroupingSupervisor | None = None
_task: Future[None] | None = None
_lock = threading.Lock()


def snapshot() -> dict[str, Any]:
    """State for /state; `{"enabled": False}` on a speaker that is not a bond
    member."""
    return snapshot_or_disabled(
        None if _supervisor is None else _supervisor.snapshot,
    )


def sync_supervisor(cfg: GroupingConfig | None = None) -> None:
    """Run the supervisor iff `cfg` (default: a fresh grouping.env read)
    makes this speaker an active bond member; start or stop it to match."""
    global _supervisor, _task
    if cfg is None:
        cfg = load_config()
    with _lock:
        if is_active_member(cfg):
            if _supervisor is None:
                _supervisor = GroupingSupervisor()
                _task = spawn_on_control_loop(
                    target=_supervisor.run,
                    name="grouping-supervisor",
                    logger=logger,
                    crash_event="grouping_supervisor.thread_crash",
                )
        elif _task is not None:
            _task.cancel()
            _supervisor = None
            _task = None
            log_event(logger, "grouping_supervisor.stop")
