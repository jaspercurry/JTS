# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Multiroom grouping's pure plan, unit names and argv builders.

A leaf: stdlib and sibling pure modules only, with no I/O, subprocess or clock,
so a caller that needs only the plan does not pay the reconciler's import cost
on a Pi Zero 2 W (ADR-0226).
"""

from __future__ import annotations

from dataclasses import dataclass

from jasper.grouping.config import SNAP_STREAM_ID, GroupingConfig
from jasper.route.dac_content_ring import DAC_CONTENT_RING_PCM
from jasper.route.grouping_ring import GROUPING_RING_PCM
from jasper.grouping.snapfifo import SNAPFIFO


SNAPSERVER_UNIT = "jasper-snapserver.service"
SNAPCLIENT_UNIT = "jasper-snapclient.service"


# Reconciler-owned env file holding the DERIVED snapcast args (the argv after argv[0],
# space-joined). The root snapserver/snapclient units never read the
# management-writable grouping.env.
#
# Deliberately NOT a unit RuntimeDirectory: that is reaped the moment its unit stops,
# which would erase args a sibling unit (or a restart) still needs. /run is tmpfs, so the
# boot reconcile recreates it before the units start.
# units start.
ARGS_DIR = "/run/jasper-grouping"
ARGS_FILE = ARGS_DIR + "/snapcast-args.env"

_SERVER_ARGS_KEY = "JASPER_SNAPSERVER_ARGS"
_CLIENT_ARGS_KEY = "JASPER_SNAPCLIENT_ARGS"


def desired_snapfifo_path(cfg: GroupingConfig) -> str:
    """The FIFO path the leader's CamillaDSP must feed, or "" when this role needs no
    producer. PURE. A leader whose active CamillaDSP config does not write the pipe is
    degraded.
    """
    if cfg.enabled and cfg.error is None and cfg.role == "leader":
        return SNAPFIFO
    return ""


@dataclass(frozen=True)
class UnitIntent:
    """A desired terminal state for one systemd unit. Source lifecycle verbs do not exist
    here: ``jasper.local_sources.source_intent`` owns them."""

    unit: str
    desired: str  # "start" | "stop"
    reason: str


@dataclass(frozen=True)
class ReconcilePlan:
    """The full set of unit intents, ordered stops before starts so a role flip tears the
    old shape down before bringing the new one up."""

    intents: tuple[UnitIntent, ...]
    summary: str


def plan(cfg: GroupingConfig) -> ReconcilePlan:
    """Decide the desired snapcast unit state from a GroupingConfig. PURE and total.

      - disabled, or enabled with cfg.error => stop both.
      - enabled, valid, leader              => start snapserver + start snapclient.
      - enabled, valid, follower            => stop snapserver + start snapclient.
    """
    if not cfg.enabled:
        return ReconcilePlan(
            intents=(
                UnitIntent(SNAPSERVER_UNIT, "stop", "grouping off"),
                UnitIntent(SNAPCLIENT_UNIT, "stop", "grouping off"),
            ),
            summary="grouping off (solo)",
        )

    if cfg.error is not None:
        # Fail-safe to SOLO: a broken bond must not also keep the household's sources parked.
        return ReconcilePlan(
            intents=(
                UnitIntent(SNAPSERVER_UNIT, "stop", "config invalid"),
                UnitIntent(SNAPCLIENT_UNIT, "stop", "config invalid"),
            ),
            summary=(f"grouping enabled but INVALID: {cfg.error} — not starting"),
        )

    if cfg.role == "leader":
        return ReconcilePlan(
            intents=(
                UnitIntent(SNAPSERVER_UNIT, "start", "leader hosts stream"),
                UnitIntent(SNAPCLIENT_UNIT, "start", "leader plays its channel"),
            ),
            summary=f"grouping leader (bond {cfg.bond_id}, channel {cfg.channel})",
        )

    return ReconcilePlan(
        intents=(
            UnitIntent(SNAPSERVER_UNIT, "stop", "follower runs no server"),
            UnitIntent(SNAPCLIENT_UNIT, "start", "follower consumes stream"),
        ),
        summary=(
            f"grouping follower (bond {cfg.bond_id}, channel {cfg.channel}, "
            f"leader {cfg.leader_addr}, sources parked)"
        ),
    )


def snapserver_argv(cfg: GroupingConfig) -> list[str]:
    """Build the snapserver command line. PURE."""
    # sampleformat is PINNED, not left to snapserver's default: CamillaDSP's File sink
    # writes 48 kHz / S16 / stereo. mode=create is pinned because snapserver must own FIFO
    # creation: it opens the read end first, so CamillaDSP's write-open cannot block.
    source = (
        f"pipe://{SNAPFIFO}?name={SNAP_STREAM_ID}"
        f"&mode=create"
        f"&sampleformat=48000:16:2"
        f"&codec={cfg.codec}"
    )
    # buffer_ms goes in the GLOBAL `--stream.buffer` flag (snapcast's end-to-end
    # capture->playout latency), NOT in the source URL: snapcast's pipe-source parser
    # SILENTLY IGNORES an unknown query key, and the bond would run its 1000 ms default.
    return [
        "snapserver",
        "--stream.source",
        source,
        "--stream.buffer",
        str(cfg.buffer_ms),
    ]


def snapclient_argv(
    cfg: GroupingConfig,
    *,
    player_alsa_device: str | None = None,
) -> list[str]:
    """Build the snapclient command line. PURE. Channel selection is a CamillaDSP or
    outputd concern, not decided here."""
    # leader_addr is passed VERBATIM: the bond wizard mints a stable mDNS .local name, which
    # snapclient re-resolves at connect time, so a follower survives a new leader IP.
    host = "127.0.0.1" if cfg.role == "leader" else cfg.leader_addr
    argv = [
        "snapclient",
        "--host",
        host,
        "--latency",
        str(cfg.client_latency_ms),
    ]
    if player_alsa_device:
        argv += ["--soundcard", player_alsa_device, "--player", "alsa"]
    return argv


def assemble_args(
    cfg: GroupingConfig,
    *,
    active_endpoint: bool = False,
) -> dict[str, str]:
    """Derive the {key: value} the units read, from a GroupingConfig. PURE.

    The values are the argv AFTER argv[0], space-joined. Both keys are ALWAYS present: a key
    is the EMPTY STRING when its unit should not run, so a started unit can never pick up
    STALE values.
    """
    if not cfg.enabled or cfg.error is not None:
        return {_SERVER_ARGS_KEY: "", _CLIENT_ARGS_KEY: ""}

    # The units invoke `/usr/bin/snap* $ARGS`, so persist only argv[1:].
    server = "" if cfg.role != "leader" else _join_args(snapserver_argv(cfg))
    # ONE snapclient shape, two rings, told apart by which end READS them: an ACTIVE
    # endpoint's own CamillaDSP captures GROUPING_RING_PCM to run Layer A, while a DUMB
    # member's outputd reads DAC_CONTENT_RING_PCM as its sole content source.
    player = GROUPING_RING_PCM if active_endpoint else DAC_CONTENT_RING_PCM
    client = _join_args(snapclient_argv(cfg, player_alsa_device=player))
    return {_SERVER_ARGS_KEY: server, _CLIENT_ARGS_KEY: client}


def _join_args(argv: list[str]) -> str:
    """Space-join argv[1:]; no element may contain whitespace, because the units word-split
    the unquoted env var."""
    tail = argv[1:]
    for a in tail:
        assert a == a.strip() and " " not in a and "\t" not in a, (
            f"snapcast arg {a!r} contains whitespace; unquoted "
            "$JASPER_SNAP*_ARGS word-splitting would mangle it"
        )
    return " ".join(tail)
