# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Fresh-read grouping state reader for ``GET /grouping`` and ``/rooms.json``.

It re-reads ``grouping.env`` on every call and never reads ``os.environ``,
which a long-lived daemon freezes at boot. The ``runtime`` block exists only
when grouping is enabled, so a solo speaker pays no ``systemctl`` probe. It
never raises: a bad file reads as all-off, a failed probe as ``"unknown"``.
"""
from __future__ import annotations

from typing import TYPE_CHECKING, Any, Callable

from jasper.platform.env_load import GROUPING_ENV_FILE
from jasper.fanin.ring_header import RingFlowState, ring_flow_state
from jasper.platform.systemd_probe import unit_states
from jasper.grouping import config
from jasper.grouping.config import SNAP_STREAM_ID, GroupingConfig
from jasper.grouping.effective_role import read_effective_role_status
from jasper.route.grouping_ring import GROUPING_RING_FILE, GROUPING_RING_PCM

if TYPE_CHECKING:
    from jasper.platform.status_types import OutputdStatus

# `.reconcile_plan` is imported inside the bonded-only branches below, never here: every
# box imports this module, but only a bonded one needs the plan.

# Seconds. Bounded so a wedged systemd can't stall a page.
_PROBE_TIMEOUT_SEC = 5

# What /sound/pair/ says for a blocked_reason of the grouping reconciler. The
# tokens are its own and those of the two active-endpoint prechecks.
_BLOCKED_DEFAULT = (
    "This speaker could not join the pair. Press Dissolve group, then create "
    "the pair again."
)
_BLOCKED_LAYOUT = (
    "This speaker cannot join the pair because its saved layout cannot be read. "
    "Open Speaker setup and save the layout again."
)
_BLOCKED_CROSSOVER = (
    "This speaker cannot join the pair because its crossover did not pass the "
    "safety check. Open Speaker setup and check the crossover."
)
_BLOCKED_BUSY = (
    "This speaker could not join the pair because its sound output was in use. "
    "Open the Status page and press Reboot speaker."
)
_BLOCKED_STUCK = (
    "This speaker could not change from paired to solo. Open the Status page "
    "and press Reboot speaker."
)
_BLOCKED_DETAIL = {
    "active_content_pcm_busy": _BLOCKED_BUSY,
    "active_content_pcm_unverified": _BLOCKED_BUSY,
    "active_speaker_topology_unknown": _BLOCKED_LAYOUT,
    "bake_graph_unprovable": _BLOCKED_CROSSOVER,
    "baseline_not_ready": (
        "This speaker cannot join the pair because its own setup is not "
        "complete. Open Speaker setup and complete it."
    ),
    "crossover_graph_unprovable": _BLOCKED_CROSSOVER,
    "crossover_inactive_state_unproven": _BLOCKED_STUCK,
    "crossover_ownership_state_unknown": _BLOCKED_STUCK,
    "crossover_teardown_failed": _BLOCKED_STUCK,
    "driver_domain_emit_refused": _BLOCKED_CROSSOVER,
    "graph_unprovable": _BLOCKED_CROSSOVER,
    "snapcast_unavailable": (
        "The software for pairs is not installed on this speaker. Connect it to "
        "the internet, then create the pair again."
    ),
    "topology_unreadable": _BLOCKED_LAYOUT,
}


def read_unit_active_states(units: list[str]) -> dict[str, str]:
    """``systemctl is-active <units…>`` → ``{unit: state}``; any error resolves every unit
    to ``"unknown"``."""
    return unit_states(units, timeout=_PROBE_TIMEOUT_SEC)


def derive_grouping_runtime(
    cfg: GroupingConfig,
    unit_states: dict[str, str],
    *,
    leader_tap_path: str = "",
    stream_clients: Any = None,
    self_name: str = "",
    want_stream: str = "",
    local_outputd_status: OutputdStatus | None = None,
) -> dict[str, Any]:
    """Combine the declared config with actual unit states into a runtime health verdict.
    PURE and total.

    ``unit_states`` maps a unit name to its ``systemctl is-active`` word.

    ``leader_tap_path`` (LEADER only) is the live music-producer feed path from
    :func:`jasper.multiroom.leader_config.active_leader_pipe_path`; "" = no producer is
    feeding the snapfifo.

    ``stream_clients`` (LEADER only): the snapserver client-binding rows from
    :func:`jasper.multiroom.snapcast_rpc.read_stream_clients`. Snapcast PERSISTS its
    group→stream binding, so a bond can be mute with every unit green and the pipe wired.
    ``None`` = not probed; the literal string ``"unreachable"`` = snapserver RPC down; a list
    → a CONNECTED client bound to a stream other than ``want_stream``, a CONNECTED client
    muted or at volume 0 (snapclient's software mixer then plays zeros), and ``self_name``'s
    own client absent are each a silent bond.

    ``local_outputd_status`` is outputd's STATUS. Its bonded lane is off on an active
    endpoint, where CamillaDSP owns the DAC path, so only an ENABLED lane can be starved.
    ``None`` = not read.

    ``health`` is ``off`` (solo), ``invalid`` (``cfg.error``; the reconciler refuses to start
    the bond), ``degraded`` (any fault above, or a unit the plan wants that is not
    ``active``) or ``ok``. Snapcast's RPC exposes no follower buffer fill, drift or time
    lock, so ``ok`` is not proof of sync.
    """
    if not cfg.enabled:
        return {"health": "off", "detail": "grouping off (solo)", "units": {}}
    if cfg.error is not None:
        return {"health": "invalid", "detail": cfg.error, "units": {}}

    from .reconcile_plan import desired_snapfifo_path, plan  # lazy: import cost on solo boxes

    expected = {it.unit: it.desired for it in plan(cfg).intents}
    units: dict[str, dict[str, str]] = {}
    down: list[str] = []
    for unit, desired in expected.items():
        actual = unit_states.get(unit, "unknown")
        units[unit] = {"expected": desired, "actual": actual}
        if desired == "start" and actual != "active":
            down.append(unit)

    if down:
        if cfg.role == "follower":
            sc = unit_states.get("jasper-snapclient.service", "unknown")
            detail = (
                f"follower not connected — snapclient {sc}; "
                f"leader {cfg.leader_addr} unreachable?"
            )
        else:
            detail = "leader degraded — " + ", ".join(
                f"{u}={unit_states.get(u, 'unknown')}" for u in down
            )
        return {"health": "degraded", "detail": detail, "units": units}

    # With nothing feeding the FIFO, snapserver streams silence while every unit reads
    # "active".
    if cfg.role == "leader" and desired_snapfifo_path(cfg) and not leader_tap_path:
        return {
            "health": "degraded",
            "detail": (
                "leader's active CamillaDSP config does not write the "
                "snapserver pipe — the stream is silent; the reconciler's "
                "bond apply did not land (check "
                "jasper-grouping-reconcile's journal)"
            ),
            "units": units,
        }

    # Unit states and the pipe config cannot see the client bindings.
    if cfg.role == "leader" and stream_clients is not None:
        if stream_clients == "unreachable":
            return {
                "health": "degraded",
                "detail": (
                    "snapserver RPC unreachable — client stream bindings "
                    "cannot be verified (run jasper-grouping-reconcile, "
                    "check jasper-snapserver)"
                ),
                "units": units,
            }
        for row in stream_clients:
            if row.get("connected") and want_stream and row.get("stream_id") != want_stream:
                return {
                    "health": "degraded",
                    "detail": (
                        f"client {row.get('name') or '?'} is bound to stream "
                        f"{row.get('stream_id') or '(none)'} (want {want_stream}) "
                        "— it hears silence; run jasper-grouping-reconcile"
                    ),
                    "units": units,
                }
            if row.get("connected") and (
                row.get("muted")
                or row.get("group_muted")
                or row.get("volume_percent", 100) == 0
            ):
                return {
                    "health": "degraded",
                    "detail": (
                        f"client {row.get('name') or '?'} is muted or at "
                        "volume 0 in snapcast — its software mixer plays "
                        "zeros; unmute via the snapcast registry"
                    ),
                    "units": units,
                }
        if self_name and not any(
            row.get("name") == self_name and row.get("connected")
            for row in stream_clients
        ):
            return {
                "health": "degraded",
                "detail": (
                    f"leader's own snapclient ({self_name}) is not connected "
                    "to snapserver — the leader cannot hear its own bond"
                ),
                "units": units,
            }

    lane = local_outputd_status.get("dac_content") if local_outputd_status else None
    if lane and lane.get("enabled") is True and lane.get("serving_fifo") is False:
        return {
            "health": "degraded",
            "detail": "local bonded output lane is not serving FIFO bytes",
            "units": units,
        }

    detail = (
        f"leader streaming (bond {cfg.bond_id})"
        if cfg.role == "leader"
        else f"follower connected to {cfg.leader_addr} (bond {cfg.bond_id})"
    )
    return {"health": "ok", "detail": detail, "units": units}


def _read_grouping_ring_state() -> RingFlowState:
    """The grouping ring's own header.

    One read-only 128-byte read of a tmpfs file, with no mmap, ALSA open or lock, so polling
    it cannot perturb a live bond.
    """
    return ring_flow_state(GROUPING_RING_FILE)


def _ring_age_ms(age_ns: int | None) -> int | None:
    """Nanosecond heartbeat age -> whole milliseconds, preserving "never"."""
    return None if age_ns is None else age_ns // 1_000_000


def _grouping_ring_signal(flow: RingFlowState) -> dict[str, Any]:
    """Project one :class:`~jasper.fanin.ring_header.RingFlowState` into the ``ring`` block.
    PURE.

    No unit state can see this: every snapcast unit reads ``active`` while the bonded
    endpoint's CamillaDSP has stopped draining the ring, and the pacing governor holds the
    writer to roughly nominal, so the journal does not announce it either.

    While ``state`` is ``reader_stalled`` nothing live is draining, so the WRITER advances
    ``read_seq`` itself, one slot per dropped publish: two polls bound the drops between
    them. Ages are milliseconds; ``None`` means that end has never stamped a heartbeat.
    """
    return {
        "pcm": GROUPING_RING_PCM,
        "path": GROUPING_RING_FILE,
        "state": flow.state,
        "detail": flow.detail,
        "writer_age_ms": _ring_age_ms(flow.writer_age_ns),
        "reader_age_ms": _ring_age_ms(flow.reader_age_ns),
        "write_seq": flow.write_seq,
        "read_seq": flow.read_seq,
        "occupancy_slots": flow.occupancy_slots,
        "writer_epoch": flow.writer_epoch,
    }


def self_client_name() -> str:
    """This speaker's snapcast client name: snapclient reports the bare hostname. "" on
    failure, which skips the own-client check."""
    try:
        import socket

        return socket.gethostname().strip()
    except OSError:
        return ""


def read_grouping_state(
    path: str = GROUPING_ENV_FILE,
    *,
    unit_state_reader: Callable[[list[str]], dict[str, str]] | None = None,
    tap_path_reader: Callable[[], str] | None = None,
    stream_clients_reader: Callable[[], Any] | None = None,
    endpoint_status_reader: Callable[[], dict[str, Any]] | None = None,
    ring_state_reader: Callable[[], RingFlowState] | None = None,
) -> dict[str, Any]:
    """Read the grouping config fresh and return a JSON-able snapshot dict for the pages.

    Never raises, and never reads ``os.environ``. A missing / unreadable / malformed file
    resolves to the disabled snapshot; an enabled-but-invalid file keeps ``enabled=True``
    with a populated ``error``.

    When grouping is ENABLED, ``runtime`` carries the live health (see
    :func:`derive_grouping_runtime`) and ``ring`` the grouping-ingress transport's own health
    (see :func:`_grouping_ring_signal`). A solo snapshot has neither key and pays no
    ``systemctl`` probe or file read. An INVALID bond's plan starts nothing, so its units
    are not probed.
    """
    cfg = config.load_config(path)
    snapshot: dict[str, Any] = {
        "enabled": cfg.enabled,
        "role": cfg.role,
        "channel": cfg.channel,
        "bond_id": cfg.bond_id,
        "leader_addr": cfg.leader_addr,
        "buffer_ms": cfg.buffer_ms,
        "codec": cfg.codec,
        "trim_db": cfg.trim_db,
        "left_delay_ms": cfg.left_delay_ms,
        "right_delay_ms": cfg.right_delay_ms,
        "peer_addr": cfg.peer_addr,
        "peer_name": cfg.peer_name,
        # Leader only: every follower recorded at bond time, so unbond can disable ALL
        # members.
        "roster": [
            {"addr": m.addr, "name": m.name, "channel": m.channel}
            for m in cfg.roster
        ],
        "error": cfg.error,
    }
    if cfg.enabled:
        states: dict[str, str] = {}
        tap = ""
        stream_clients: Any = None
        if cfg.error is None:
            from .reconcile_plan import plan  # lazy: import cost on solo boxes

            reader = unit_state_reader or read_unit_active_states
            states = reader([it.unit for it in plan(cfg).intents])
            if cfg.role == "leader":
                if tap_path_reader is None:
                    from .leader_config import active_leader_pipe_path
                    tap_path_reader = active_leader_pipe_path
                tap = tap_path_reader()
                # An RPC failure maps to the explicit "unreachable" verdict: an
                # unverifiable bond is a degraded bond.
                if stream_clients_reader is None:
                    # The CACHED probe: open pages poll, and a hung snapserver costs the
                    # RPC timeout per probe. The doctor uses the FRESH variant.
                    from .snapcast_rpc import read_stream_clients_cached
                    stream_clients_reader = read_stream_clients_cached
                stream_clients = stream_clients_reader()
                if stream_clients is None:
                    stream_clients = "unreachable"
        snapshot["runtime"] = derive_grouping_runtime(
            cfg, states, leader_tap_path=tap,
            stream_clients=stream_clients,
            self_name=self_client_name(),
            want_stream=SNAP_STREAM_ID,
        )

        # Only on an active endpoint, or when an active-endpoint bond was REFUSED and the
        # box fell back to solo.
        endpoint = (endpoint_status_reader or read_effective_role_status)()
        endpoint_follower = endpoint.get("active_follower")
        endpoint_leader = endpoint.get("active_leader")
        if endpoint_follower or endpoint_leader or endpoint.get("blocked_reason"):
            snapshot["endpoint"] = {
                "mode": (
                    "active_crossover"
                    if endpoint_follower or endpoint_leader
                    else "blocked"
                ),
                "role": (
                    "leader" if endpoint_leader
                    else "follower" if endpoint_follower
                    else ""
                ),
                "blocked_reason": endpoint.get("blocked_reason", ""),
            }
        blocked = endpoint.get("blocked_reason")
        # A role change that failed keeps its in-progress token until a later
        # reconcile succeeds, so that token must not hide the runtime's fault.
        if cfg.error is None and blocked and blocked != "role_transition_in_progress":
            snapshot["runtime"]["detail"] = _BLOCKED_DETAIL.get(
                blocked, _BLOCKED_DEFAULT
            )

        # The first-enable apt install, so the wizard can show "Installing Snapcast…".
        # Present only once the reconciler has written a status.
        from .provision import read_provision_status

        provision = read_provision_status()
        if provision.get("state"):
            snapshot["provision"] = provision

        # Grouping-ingress ring health (#2786). Wrapped so this block can never null the
        # whole grouping section.
        try:
            snapshot["ring"] = _grouping_ring_signal(
                (ring_state_reader or _read_grouping_ring_state)()
            )
        except (OSError, RuntimeError, TypeError, ValueError):
            snapshot["ring"] = None
    return snapshot


# The GET /grouping wire contract. jasper-control's handler PRODUCES it and
# jasper.multiroom.peers CONSUMES it in another daemon; both go through the builder and
# parsers below, so the two cannot drift.

# The snapshot stays nested so a fail-soft read returns {"grouping": null} unambiguously.
# ``readiness`` is the small pre-mutation verdict consumed by the bond preflight.
GROUPING_RESPONSE_KEY = "grouping"
GROUPING_READINESS_KEY = "readiness"


def grouping_response(
    grouping: dict | None,
    *,
    readiness: dict | None,
) -> dict:
    """Build the GET /grouping wire body. ``grouping`` is None on a fail-soft read,
    ``readiness`` when that verdict could not be derived.
    """
    return {
        GROUPING_RESPONSE_KEY: grouping,
        GROUPING_READINESS_KEY: readiness,
    }


def parse_grouping_response(body: object) -> dict | None:
    """Extract the inner grouping snapshot from a GET /grouping body. None when it is absent
    or not a dict: "unknown", so it can never spuriously match a bond_id."""
    if not isinstance(body, dict):
        return None
    inner = body.get(GROUPING_RESPONSE_KEY)
    return inner if isinstance(inner, dict) else None


def parse_grouping_readiness(body: object) -> dict | None:
    """Extract a valid grouping-readiness verdict from GET /grouping.

    Missing, null or malformed readiness is None, which makes the bond preflight fail
    closed. Extra keys are preserved so the wire contract can grow additively.
    """
    if not isinstance(body, dict):
        return None
    inner = body.get(GROUPING_READINESS_KEY)
    if not isinstance(inner, dict):
        return None
    if not isinstance(inner.get("allowed"), bool):
        return None
    if not isinstance(inner.get("detail"), str):
        return None
    return inner
